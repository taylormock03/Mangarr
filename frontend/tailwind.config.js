// Rebuild static/css/tailwind.css after adding classes to templates (run from frontend/):
//   tailwindcss -c tailwind.config.js -i tailwind.input.css -o static/css/tailwind.css --minify
// The standalone Tailwind CLI v3.4 needs no Node.js install.
/** @type {import('tailwindcss').Config} */
module.exports = {
  content: ["./templates/**/*.html", "./static/js/**/*.js"],
  theme: {
    screens: {
      sm: "640px",
      md: "768px",
      lg: "1024px",
      xl: "1280px",
      "2xl": "1536px",
    },
    extend: {
      fontFamily: {
        sans: [
          '"Inter Variable"',
          "ui-sans-serif",
          "system-ui",
          "-apple-system",
          '"Segoe UI"',
          "Roboto",
          "sans-serif",
        ],
      },
      colors: {
        brand: {
          400: "#60a5fa",
          500: "#3b82f6",
          600: "#2563eb",
        },
      },
      maxWidth: {
        page: "1920px",
      },
    },
  },
  plugins: [],
};
