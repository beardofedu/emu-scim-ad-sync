document.querySelectorAll("pre").forEach((pre) => {
  const btn = document.createElement("button");
  btn.className = "copy";
  btn.type = "button";
  btn.textContent = "Copy";
  btn.addEventListener("click", async () => {
    const code = pre.querySelector("code");
    try {
      await navigator.clipboard.writeText((code || pre).innerText);
      btn.textContent = "Copied";
    } catch {
      btn.textContent = "Press Ctrl+C";
    }
    setTimeout(() => (btn.textContent = "Copy"), 1500);
  });
  pre.appendChild(btn);
});

const menu = document.querySelector(".menu");
if (menu) {
  menu.addEventListener("click", () => document.querySelector("nav.side").classList.toggle("open"));
}

document.querySelectorAll(".checklist input[type=checkbox]").forEach((box) => {
  const key = "emu-scim-check:" + location.pathname + ":" + box.id;
  box.checked = localStorage.getItem(key) === "1";
  box.addEventListener("change", () => localStorage.setItem(key, box.checked ? "1" : "0"));
});
