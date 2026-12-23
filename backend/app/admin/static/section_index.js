// Section index scroll-spy for the settings page. Presentation only: marks the link of the
// section being read with an "active" class. No network, no state; without
// IntersectionObserver the plain #hash links still work.
(function () {
  "use strict";
  if (!("IntersectionObserver" in window)) return;
  var links = Array.prototype.slice.call(
    document.querySelectorAll(".section-index a[href^='#']")
  );
  if (!links.length) return;

  var byId = {};
  var sections = [];
  links.forEach(function (link) {
    var section = document.getElementById(link.getAttribute("href").slice(1));
    if (!section) return;
    byId[section.id] = link;
    sections.push(section);
  });

  var visible = {};

  function mark() {
    var current = null;
    for (var i = 0; i < sections.length; i += 1) {
      if (visible[sections[i].id]) { current = sections[i].id; break; }
    }
    if (current === null) return;
    links.forEach(function (link) {
      var on = link === byId[current];
      link.classList.toggle("active", on);
      if (on) link.setAttribute("aria-current", "location");
      else link.removeAttribute("aria-current");
    });
  }

  var observer = new IntersectionObserver(function (entries) {
    entries.forEach(function (entry) { visible[entry.target.id] = entry.isIntersecting; });
    mark();
  }, { rootMargin: "-15% 0px -65% 0px", threshold: 0 });

  sections.forEach(function (section) { observer.observe(section); });
})();
