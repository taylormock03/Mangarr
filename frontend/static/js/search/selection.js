// Bulk-add selection for the search page, shared by every results page in this tab.
(() => {
  // sessionStorage keeps the selection across result pages and reloads, and drops it with the tab.
  const STORAGE_KEY = "mangarr.search.selection";

  function isItem(value) {
    return value !== null && typeof value === "object" && typeof value.id === "string" && typeof value.title === "string";
  }

  function load() {
    try {
      const stored = JSON.parse(window.sessionStorage.getItem(STORAGE_KEY) || "[]");
      return Array.isArray(stored) ? stored.filter(isItem) : [];
    } catch {
      return [];
    }
  }

  document.addEventListener("alpine:init", () => {
    window.Alpine.store("selection", {
      items: load(),

      get count() {
        return this.items.length;
      },

      has(id) {
        return this.items.some((item) => item.id === id);
      },

      set(id, title, selected) {
        if (selected && !this.has(id)) {
          this.items.push({ id, title });
        } else if (!selected) {
          this.items = this.items.filter((item) => item.id !== id);
        }
        this.save();
      },

      remove(id) {
        this.set(id, "", false);
      },

      clear() {
        this.items = [];
        this.save();
      },

      save() {
        try {
          if (this.items.length) {
            window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(this.items));
          } else {
            window.sessionStorage.removeItem(STORAGE_KEY);
          }
        } catch {
          // Blocked or full storage still leaves the in-memory selection for this page.
        }
      },
    });
  });
})();
