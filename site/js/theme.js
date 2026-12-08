// One light/dark choice for every nextsession.in site (home, brief, margins, scanner),
// kept in a cookie they all share. Runs before the page paints, so there's no flash.
(function () {
  var r = document.documentElement;
  var read = function () { var m = document.cookie.match(/(?:^|; )ns-theme=(dark|light)/); return m ? m[1] : "light"; };
  r.dataset.theme = read();
  window.nsTheme = {
    set: function (t) {
      r.dataset.theme = t;
      var d = /(^|\.)nextsession\.in$/.test(location.hostname) ? "; domain=nextsession.in" : "";
      document.cookie = "ns-theme=" + t + d + "; path=/; max-age=31536000; samesite=lax" + (location.protocol === "https:" ? "; secure" : "");
    }
  };
  // switched on another nextsession page, then came back (tab switch or Back button): follow it
  var sync = function () {
    var t = read();
    if (t !== r.dataset.theme) { r.dataset.theme = t; document.dispatchEvent(new Event("ns-theme")); }
  };
  document.addEventListener("visibilitychange", function () { if (document.visibilityState === "visible") sync(); });
  window.addEventListener("pageshow", sync);
  window.addEventListener("focus", sync);
})();
