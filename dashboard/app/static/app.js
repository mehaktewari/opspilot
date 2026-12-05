// OpsPilot: theme switch, press-twice confirmation, and a busy state for slow forms. No dependencies.
(function () {
  var KEY = "opspilot-theme";
  function stored() { try { return localStorage.getItem(KEY); } catch (e) { return null; } }
  function save(v) { try { localStorage.setItem(KEY, v); } catch (e) { /* private mode */ } }
  function preferred() {
    return stored() || (window.matchMedia && matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  }
  document.documentElement.dataset.theme = preferred();   // runs in <head>: no flash

  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("[data-theme-toggle]").forEach(function (b) {
      function label() { b.textContent = document.documentElement.dataset.theme === "dark" ? "Light" : "Dark"; }
      label();
      b.addEventListener("click", function () {
        var next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
        document.documentElement.dataset.theme = next; save(next);
        document.querySelectorAll("[data-theme-toggle]").forEach(function (x) { x.textContent = next === "dark" ? "Light" : "Dark"; });
      });
    });

    // Forms that change something real ask for a second press instead of a pop-up.
    document.querySelectorAll("form[data-confirm]").forEach(function (f) {
      var btn = f.querySelector("button"), armed = false, text = btn.textContent, timer;
      f.addEventListener("submit", function (ev) {
        if (armed) return;
        ev.preventDefault(); armed = true;
        btn.textContent = "Press again to confirm"; btn.classList.add("armed");
        f.querySelector(".confirm-text") || f.insertAdjacentHTML("beforeend", '<p class="muted small confirm-text"></p>');
        f.querySelector(".confirm-text").textContent = f.dataset.confirm;
        timer = setTimeout(function () { armed = false; btn.textContent = text; btn.classList.remove("armed"); }, 6000);
      });
    });

    // Slow forms (asking the AI) show that they are working.
    document.querySelectorAll("form[data-busy]").forEach(function (f) {
      f.addEventListener("submit", function () {
        var b = f.querySelector("button");
        b.disabled = true; b.textContent = f.dataset.busy;
      });
    });
  });
})();
