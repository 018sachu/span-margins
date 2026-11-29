// Applied before the page renders, so a saved dark/light choice doesn't flash.
// A file rather than an inline <script>, so the Content-Security-Policy can forbid inline scripts.
try { var t = localStorage.getItem("span-theme"); if (t) document.documentElement.dataset.theme = t; } catch (e) {}
