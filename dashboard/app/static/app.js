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

    // New passwords: tick the rules off while typing. The server checks the same rules (auth.py),
    // this only helps people get it right the first time.
    var pw = document.querySelector("input[data-strength]");
    if (pw) {
      var form = pw.form, box = document.getElementById("pw-rules");
      var again = form.querySelector("input[data-confirm-of]");
      var common = ["password", "passw0rd", "qwerty", "letmein", "welcome", "iloveyou", "admin", "changeme",
                    "secret", "monkey", "dragon", "sunshine", "football", "opspilot", "devops", "abc123", "india"];
      var runs = ["abcdefghijklmnopqrstuvwxyz", "qwertyuiopasdfghjklzxcvbnm", "01234567890"];
      function kinds(p) { return [/[a-z]/, /[A-Z]/, /[0-9]/, /[^A-Za-z0-9]/].filter(function (r) { return r.test(p); }).length; }
      function hasRun(low) {
        return runs.some(function (seq) {
          for (var i = 0; i + 6 <= seq.length; i++) {
            var part = seq.slice(i, i + 6);
            if (low.indexOf(part) >= 0 || low.indexOf(part.split("").reverse().join("")) >= 0) return true;
          }
          return false;
        });
      }
      function check() {
        var p = pw.value, low = p.toLowerCase();
        var user = ((form.querySelector("[name=username]") || {}).value || "").toLowerCase();
        var name = ((form.querySelector("[name=display_name]") || {}).value || "").toLowerCase();
        var parts = [user].concat(name.split(/\W+/).filter(function (w) { return w.length >= 4; }));
        var core = low.replace(/[^a-z]/g, "");
        var ok = {
          length: p.length >= 12,
          mix: p.length >= 20 || (p.length >= 12 && kinds(p) >= 3),
          common: p.length > 0 && common.indexOf(core) < 0 && new Set(p).size >= 5 && !hasRun(low),
          name: p.length > 0 && !parts.some(function (w) { return w.length >= 3 && low.indexOf(w) >= 0; }),
          match: !!again && again.value.length > 0 && again.value === p
        };
        var score = 0;
        box.querySelectorAll("[data-rule]").forEach(function (li) {
          var good = ok[li.dataset.rule]; li.classList.toggle("met", good); if (good) score++;
        });
        var strong = ok.length && ok.mix && ok.common && ok.name;
        box.dataset.level = !p ? "" : strong ? (p.length >= 16 ? "great" : "good") : score >= 2 ? "fair" : "weak";
        box.querySelector(".pw-verdict").textContent = !p ? "A strong password needs:" :
          strong ? (p.length >= 16 ? "Strong password." : "Good password. Longer is even better.") : "Not strong enough yet:";
      }
      ["input", "change"].forEach(function (ev) {
        form.addEventListener(ev, check);
      });
      check();
    }

    // Slow forms (asking the AI) show that they are working.
    document.querySelectorAll("form[data-busy]").forEach(function (f) {
      f.addEventListener("submit", function () {
        var b = f.querySelector("button");
        b.disabled = true; b.textContent = f.dataset.busy;
      });
    });
  });
})();
