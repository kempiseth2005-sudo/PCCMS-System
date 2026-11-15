// Runs in <head> before first paint to avoid a light/dark flash.
(function () {
  try {
    var t = localStorage.getItem("pccms-theme");
    if (!t) t = window.matchMedia && matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", t);
  } catch (e) { document.documentElement.setAttribute("data-theme", "light"); }
})();
// Admin rail state ("collapsed" | "expanded"); unset means the width-based default in admin.css.
(function () {
  try {
    var r = localStorage.getItem("pccms-rail");
    if (r === "collapsed" || r === "expanded") document.documentElement.setAttribute("data-rail", r);
  } catch (e) {}
})();
