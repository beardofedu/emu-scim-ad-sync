(function () {
  var status = document.getElementById("copy-status");

  document.querySelectorAll(".code-block").forEach(function (block) {
    var header = block.querySelector(".code-block-header");
    var label = block.querySelector(".code-block-label");
    var code = block.querySelector("pre code") || block.querySelector("pre");
    if (!header || !code || !navigator.clipboard) return;
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn btn-sm";
    btn.appendChild(document.createTextNode("Copy"));
    var sr = document.createElement("span");
    sr.className = "sr-only";
    sr.textContent = " " + (label ? label.textContent : "") + " code";
    btn.appendChild(sr);
    btn._copyOriginal = "Copy";
    btn._copyTimer = null;
    btn.addEventListener("click", function () {
      navigator.clipboard.writeText(code.innerText).then(
        function () { announce(btn, "Copied", "Code copied to clipboard"); },
        function () { announce(btn, "Copy failed", "Copy failed. Select the code and press Ctrl+C."); }
      );
    });
    header.appendChild(btn);
  });

  function announce(btn, visible, spoken) {
    if (btn._copyTimer) clearTimeout(btn._copyTimer);
    btn.firstChild.textContent = visible;
    if (status) {
      status.textContent = "";
      setTimeout(function () { status.textContent = spoken; }, 50);
    }
    btn._copyTimer = setTimeout(function () {
      btn.firstChild.textContent = btn._copyOriginal;
      btn._copyTimer = null;
    }, 2000);
  }

  // Make horizontally scrollable code blocks and tables reachable by keyboard.
  function markScrollable() {
    var codeIndex = 0;
    var tableIndex = 0;
    document.querySelectorAll(".code-block pre, .table-wrap").forEach(function (el) {
      var isCode = !el.classList.contains("table-wrap");
      if (isCode) codeIndex++;
      else tableIndex++;
      if (el.scrollWidth > el.clientWidth + 1) {
        el.setAttribute("tabindex", "0");
        if (el.classList.contains("table-wrap")) {
          el.setAttribute("role", "region");
          var heading = findPreviousHeading(el);
          el.setAttribute("aria-label", "Table " + tableIndex + (heading ? " (" + heading + ")" : "") + ", scrollable");
        } else {
          var lbl = el.dataset.label && document.getElementById(el.dataset.label);
          el.setAttribute("role", "region");
          el.setAttribute("aria-label", "Code example " + codeIndex + (lbl ? " (" + lbl.textContent + ")" : "") + ", scrollable");
        }
      } else if (el.getAttribute("tabindex") === "0") {
        el.removeAttribute("tabindex");
        el.removeAttribute("role");
        el.removeAttribute("aria-label");
      }
    });
  }
  function findPreviousHeading(el) {
    var node = el.previousElementSibling;
    while (node) {
      if (/^H[2-6]$/.test(node.tagName)) return node.textContent.trim();
      node = node.previousElementSibling;
    }
    return "";
  }
  markScrollable();
  window.addEventListener("resize", markScrollable);

  // Mobile navigation toggle.
  var menu = document.querySelector(".site-menu-btn");
  var nav = document.getElementById("site-nav");
  if (menu && nav) {
    menu.addEventListener("click", function () {
      var open = nav.classList.toggle("is-open");
      menu.setAttribute("aria-expanded", open ? "true" : "false");
      if (open) {
        var first = nav.querySelector("a");
        if (first) first.focus();
      }
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && nav.classList.contains("is-open")) {
        nav.classList.remove("is-open");
        menu.setAttribute("aria-expanded", "false");
        menu.focus();
      }
    });
  }

  // Remember checklist progress in this browser.
  document.querySelectorAll(".checklist input[type=checkbox]").forEach(function (box) {
    var key = "emu-scim-check:" + location.pathname + ":" + box.id;
    try {
      box.checked = localStorage.getItem(key) === "1";
      box.addEventListener("change", function () { localStorage.setItem(key, box.checked ? "1" : "0"); });
    } catch (e) { /* storage unavailable */ }
  });
})();
