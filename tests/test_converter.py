"""Calibre Converter with every ebook-convert and ebook-meta call mocked."""
import asyncio
import signal
from pathlib import Path

import pytest

from config.paths import temp_dir
from services.converter import CONVERT_TIMEOUT_SECONDS, CalibreConverter
from services.errors import ConversionError
from tests.fakes import SubprocessRecorder


class FakeCalibre:
    """Writes the files a successful Calibre call would leave behind."""

    def __init__(self) -> None:
        self.recorder = SubprocessRecorder()
        self.cover_bytes: bytes | None = b"cover image"
        self.write_output = True
        self.missing: set[str] = set()
        self.work_dirs_seen: list[Path] = []

    @property
    def calls(self):
        return self.recorder.calls

    @property
    def processes(self):
        return self.recorder.processes

    def queue(self, **script):
        return self.recorder.queue(**script)

    async def __call__(self, program, *args, **kwargs):
        if program in self.missing:
            raise FileNotFoundError(2, "No such file or directory", program)
        argv = [program, *args]
        process = await self.recorder.create_subprocess_exec(program, *args, **kwargs)
        if program == "ebook-convert":
            self.work_dirs_seen.append(Path(argv[2]).parent)
        if process.script.returncode != 0 or process.script.hang:
            return process
        if program == "ebook-meta" and "--get-cover" in argv and self.cover_bytes is not None:
            Path(argv[argv.index("--get-cover") + 1]).write_bytes(self.cover_bytes)
        elif program == "ebook-convert" and self.write_output:
            Path(argv[2]).write_bytes(b"converted")
        return process


@pytest.fixture
def calibre():
    return FakeCalibre()


@pytest.fixture
def data_dir(tmp_dir):
    return tmp_dir / "data"


@pytest.fixture
def converter(data_dir, calibre):
    return CalibreConverter(data_dir, create_subprocess_exec=calibre)


@pytest.fixture
def epub(tmp_dir):
    folder = tmp_dir / "library" / "Blue Sky"
    folder.mkdir(parents=True)
    path = folder / "Blue Sky Vol. 1.epub"
    path.write_bytes(b"epub")
    return path


def _temp_entries(data_dir):
    root = temp_dir(data_dir)
    return sorted(root.iterdir()) if root.exists() else []


async def test_convert_builds_argument_lists_inside_the_data_directory(converter, calibre, data_dir, epub):
    await converter.convert(epub, "mobi")

    work = calibre.work_dirs_seen[0]
    assert work.parent == temp_dir(data_dir)
    assert calibre.calls == [
        ["ebook-meta", str(epub), "--get-cover", str(work / "cover.jpg")],
        ["ebook-convert", str(epub), str(work / "output.mobi"), "--cover", str(work / "cover.jpg")],
    ]


async def test_convert_runs_calibre_without_a_shell_or_stdin(converter, calibre, epub):
    await converter.convert(epub, "azw3")

    for process in calibre.processes:
        assert "shell" not in process.kwargs
        assert process.kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert process.kwargs["stdout"] == asyncio.subprocess.PIPE
        assert process.kwargs["stderr"] == asyncio.subprocess.PIPE


async def test_convert_passes_relative_sources_as_absolute_paths(converter, calibre, epub, monkeypatch):
    # A relative path starting with "-" would otherwise read as a Calibre option.
    monkeypatch.chdir(epub.parent)

    result = await converter.convert(Path(epub.name), "mobi")

    assert calibre.calls[1][1] == str(epub)
    assert result == epub.with_suffix(".mobi")


@pytest.mark.parametrize(
    ("requested", "suffix"),
    [("mobi", ".mobi"), ("azw3", ".azw3"), ("AZW3", ".azw3"), (".mobi", ".mobi")],
)
async def test_convert_success_replaces_the_epub_with_the_converted_file(converter, calibre, epub, requested, suffix):
    result = await converter.convert(epub, requested)

    assert result == epub.with_suffix(suffix)
    assert result.read_bytes() == b"converted"
    assert not epub.exists()
    assert Path(calibre.calls[1][2]).name == f"output{suffix}"


async def test_convert_overwrites_an_existing_converted_file(converter, epub):
    epub.with_suffix(".mobi").write_bytes(b"stale")

    result = await converter.convert(epub, "mobi")

    assert result.read_bytes() == b"converted"
    assert sorted(p.name for p in epub.parent.iterdir()) == ["Blue Sky Vol. 1.mobi"]


async def test_convert_failure_keeps_the_epub_and_reports_calibre_stderr(converter, calibre, epub):
    calibre.queue()
    calibre.queue(returncode=2, stdout=b"progress\n", stderr=b"Traceback\nValueError: bad epub\n")

    with pytest.raises(ConversionError) as caught:
        await converter.convert(epub, "mobi")

    assert str(caught.value) == "ebook-convert failed with exit code 2: Traceback\nValueError: bad epub"
    assert epub.read_bytes() == b"epub"
    assert not epub.with_suffix(".mobi").exists()


async def test_convert_failure_falls_back_to_stdout_and_strips_control_characters(converter, calibre, epub):
    calibre.queue()
    calibre.queue(returncode=1, stdout=b"\x1b[31mInvalid\x07 input\x1b[0m\n")

    with pytest.raises(ConversionError) as caught:
        await converter.convert(epub, "mobi")

    message = str(caught.value)
    assert message.startswith("ebook-convert failed with exit code 1: ")
    assert "\x1b" not in message and "\x07" not in message
    assert "Invalid input" in message


async def test_convert_failure_keeps_only_the_last_lines_of_output(converter, calibre, epub):
    calibre.queue()
    calibre.queue(returncode=1, stderr="\n".join(f"line {n}" for n in range(50)).encode())

    with pytest.raises(ConversionError) as caught:
        await converter.convert(epub, "mobi")

    tail = str(caught.value).split(": ", 1)[1].splitlines()
    assert tail == [f"line {n}" for n in range(30, 50)]


async def test_convert_failure_without_output_reports_the_exit_code(converter, calibre, epub):
    calibre.queue()
    calibre.queue(returncode=3)

    with pytest.raises(ConversionError, match=r"^ebook-convert failed with exit code 3$"):
        await converter.convert(epub, "mobi")
    assert epub.exists()


async def test_convert_fails_when_calibre_writes_no_output(converter, calibre, epub):
    calibre.write_output = False

    with pytest.raises(ConversionError, match="without writing an output file"):
        await converter.convert(epub, "mobi")
    assert epub.exists()
    assert not epub.with_suffix(".mobi").exists()


async def test_convert_fails_when_ebook_convert_cannot_start(converter, calibre, epub):
    calibre.missing.add("ebook-convert")

    with pytest.raises(ConversionError, match="Could not start ebook-convert"):
        await converter.convert(epub, "mobi")
    assert epub.exists()


async def test_convert_timeout_kills_calibre_and_keeps_the_epub(data_dir, calibre, epub):
    converter = CalibreConverter(data_dir, timeout=0.06, create_subprocess_exec=calibre)
    calibre.queue()
    calibre.queue(hang=True)

    with pytest.raises(ConversionError, match=r"^ebook-convert timed out after 0\.001 minutes$"):
        await converter.convert(epub, "mobi")

    assert calibre.processes[1].signals == [signal.SIGKILL]
    assert epub.read_bytes() == b"epub"
    assert not epub.with_suffix(".mobi").exists()


def test_default_timeout_is_thirty_minutes_per_file():
    assert CONVERT_TIMEOUT_SECONDS == 30 * 60


async def test_cancelled_conversion_kills_calibre_and_removes_the_temp_folder(converter, calibre, data_dir, epub):
    calibre.queue()
    calibre.queue(hang=True)
    task = asyncio.create_task(converter.convert(epub, "mobi"))
    while len(calibre.processes) < 2:
        await asyncio.sleep(0)
    await asyncio.sleep(0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert calibre.processes[1].signals == [signal.SIGKILL]
    assert _temp_entries(data_dir) == []
    assert epub.exists()


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param({}, id="success"),
        pytest.param({"returncode": 1, "stderr": b"boom"}, id="failure"),
        pytest.param({"hang": True}, id="timeout"),
    ],
)
async def test_convert_always_removes_its_temp_folder(data_dir, calibre, epub, outcome):
    converter = CalibreConverter(data_dir, timeout=0.05, create_subprocess_exec=calibre)
    calibre.queue()
    calibre.queue(**outcome)

    try:
        await converter.convert(epub, "mobi")
    except ConversionError:
        pass

    assert len(calibre.work_dirs_seen) == 1
    assert not calibre.work_dirs_seen[0].exists()
    assert _temp_entries(data_dir) == []


@pytest.mark.parametrize("target", ["cbz", "pdf", "epub", "docx"])
async def test_convert_rejects_formats_calibre_is_not_used_for(converter, calibre, epub, target):
    with pytest.raises(ConversionError, match="Unsupported conversion format"):
        await converter.convert(epub, target)
    assert calibre.calls == []
    assert epub.exists()


async def test_convert_rejects_a_source_that_is_not_an_epub(converter, calibre, epub):
    cbz = epub.with_suffix(".cbz")
    cbz.write_bytes(b"cbz")

    with pytest.raises(ConversionError, match="Not an EPUB file"):
        await converter.convert(cbz, "mobi")
    assert calibre.calls == []


async def test_convert_rejects_a_missing_epub(converter, calibre, epub):
    epub.unlink()

    with pytest.raises(ConversionError, match="EPUB file not found"):
        await converter.convert(epub, "mobi")
    assert calibre.calls == []


# The embedded cover is carried into the converted file when there is one, and
# conversion goes ahead without it otherwise.


@pytest.mark.parametrize(
    "cover_step",
    [
        pytest.param({"returncode": 1, "stderr": b"no cover"}, id="ebook-meta-fails"),
        pytest.param({}, id="no-cover-written"),
    ],
)
async def test_convert_without_an_embedded_cover_omits_the_cover_option(converter, calibre, epub, cover_step):
    calibre.cover_bytes = None
    calibre.queue(**cover_step)

    result = await converter.convert(epub, "mobi")

    assert "--cover" not in calibre.calls[1]
    assert result.exists()


async def test_convert_ignores_an_empty_extracted_cover(converter, calibre, epub):
    calibre.cover_bytes = b""

    await converter.convert(epub, "mobi")

    assert "--cover" not in calibre.calls[1]


async def test_convert_goes_ahead_when_ebook_meta_cannot_start(converter, calibre, epub):
    calibre.missing.add("ebook-meta")

    result = await converter.convert(epub, "azw3")

    work = calibre.work_dirs_seen[0]
    assert calibre.calls == [["ebook-convert", str(epub), str(work / "output.azw3")]]
    assert result == epub.with_suffix(".azw3")


@pytest.mark.parametrize("suffix", [".epub", ".mobi", ".azw3"])
async def test_embed_cover_runs_ebook_meta_with_the_main_cover(converter, calibre, tmp_dir, suffix):
    volume = tmp_dir / f"Blue Sky Vol. 1{suffix}"
    volume.write_bytes(b"book")
    cover = tmp_dir / "cover.jpg"
    cover.write_bytes(b"jpeg")

    await converter.embed_cover(volume, cover)

    assert calibre.calls == [["ebook-meta", str(volume), "--cover", str(cover)]]
    assert "shell" not in calibre.processes[0].kwargs


@pytest.mark.parametrize("suffix", [".cbz", ".pdf"])
async def test_embed_cover_skips_formats_without_an_embedded_cover(converter, calibre, tmp_dir, suffix):
    volume = tmp_dir / f"Blue Sky Vol. 1{suffix}"
    volume.write_bytes(b"book")
    cover = tmp_dir / "cover.jpg"
    cover.write_bytes(b"jpeg")

    await converter.embed_cover(volume, cover)

    assert calibre.calls == []


async def test_embed_cover_without_a_main_cover_leaves_the_file_unchanged(converter, calibre, tmp_dir):
    volume = tmp_dir / "Blue Sky Vol. 1.epub"
    volume.write_bytes(b"book")

    await converter.embed_cover(volume, tmp_dir / "missing.jpg")

    assert calibre.calls == []
    assert volume.read_bytes() == b"book"


async def test_embed_cover_failure_raises_with_the_calibre_message(converter, calibre, tmp_dir):
    volume = tmp_dir / "Blue Sky Vol. 1.epub"
    volume.write_bytes(b"book")
    cover = tmp_dir / "cover.jpg"
    cover.write_bytes(b"jpeg")
    calibre.queue(returncode=1, stderr=b"Not a valid image\n")

    with pytest.raises(ConversionError, match=r"^ebook-meta failed with exit code 1: Not a valid image$"):
        await converter.embed_cover(volume, cover)


async def test_embed_cover_timeout_kills_ebook_meta(data_dir, calibre, tmp_dir):
    converter = CalibreConverter(data_dir, timeout=0.05, create_subprocess_exec=calibre)
    volume = tmp_dir / "Blue Sky Vol. 1.mobi"
    volume.write_bytes(b"book")
    cover = tmp_dir / "cover.jpg"
    cover.write_bytes(b"jpeg")
    calibre.queue(hang=True)

    with pytest.raises(ConversionError, match="ebook-meta timed out"):
        await converter.embed_cover(volume, cover)
    assert calibre.processes[0].signals == [signal.SIGKILL]


# Copies for Save to device leave the Library file as it is.


@pytest.fixture
def copy_output(data_dir):
    return data_dir / "device-copies" / "1" / "0123456789abcdef.mobi"


async def test_convert_copy_converts_in_the_work_folder_and_installs_the_copy(
    converter, calibre, data_dir, epub, copy_output
):
    result = await converter.convert_copy(epub, "mobi", copy_output)

    work = calibre.work_dirs_seen[0]
    assert work.parent == temp_dir(data_dir)
    assert calibre.calls == [
        ["ebook-meta", str(epub), "--get-cover", str(work / "cover.jpg")],
        ["ebook-convert", str(epub), str(work / "output.mobi"), "--cover", str(work / "cover.jpg")],
    ]
    assert result == copy_output
    assert copy_output.read_bytes() == b"converted"
    assert sorted(path.name for path in copy_output.parent.iterdir()) == [copy_output.name]
    assert _temp_entries(data_dir) == []


async def test_convert_copy_keeps_the_source(converter, epub, copy_output):
    await converter.convert_copy(epub, "mobi", copy_output)

    assert epub.read_bytes() == b"epub"
    assert sorted(path.name for path in epub.parent.iterdir()) == [epub.name]


@pytest.mark.parametrize(("source_suffix", "target"), [(".cbz", "epub"), (".pdf", "azw3"), (".mobi", "pdf")])
async def test_convert_copy_reads_every_format_calibre_reads(converter, calibre, epub, data_dir, source_suffix, target):
    source = epub.with_suffix(source_suffix)
    source.write_bytes(b"book")
    output = data_dir / "device-copies" / "1" / f"0123456789abcdef.{target}"

    await converter.convert_copy(source, target, output)

    assert calibre.calls[-1][:2] == ["ebook-convert", str(source)]
    assert output.read_bytes() == b"converted"


@pytest.mark.parametrize("target", ["cbz", "epub", "docx"])
async def test_convert_copy_rejects_cbz_the_source_format_and_unknown_targets(
    converter, calibre, epub, copy_output, target
):
    with pytest.raises(ConversionError, match="Unsupported conversion format"):
        await converter.convert_copy(epub, target, copy_output.with_suffix("." + target))
    assert calibre.calls == []


async def test_convert_copy_failure_raises_and_leaves_no_copy(converter, calibre, data_dir, epub, copy_output):
    calibre.queue()
    calibre.queue(returncode=2, stderr=b"Traceback\nValueError: bad epub\n")

    with pytest.raises(ConversionError, match=r"^ebook-convert failed with exit code 2: Traceback"):
        await converter.convert_copy(epub, "mobi", copy_output)

    assert not copy_output.exists()
    assert not copy_output.parent.exists() or list(copy_output.parent.iterdir()) == []
    assert epub.read_bytes() == b"epub"
    assert _temp_entries(data_dir) == []
