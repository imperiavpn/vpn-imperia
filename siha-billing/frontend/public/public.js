"use strict";

const toggle = document.querySelector(".grid-button");
const navigation = document.querySelector("#navigation");
function setMenu(open) {
  toggle.setAttribute("aria-expanded", String(open));
  navigation.classList.toggle("open", open);
}
toggle.addEventListener("click", () => setMenu(!navigation.classList.contains("open")));
document.addEventListener("click", event => {
  if (!toggle.contains(event.target)) setMenu(false);
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && navigation.classList.contains("open")) {
    setMenu(false);
    toggle.focus();
  }
});
document.addEventListener("focusin", event => {
  if (!event.target.closest(".bar")) setMenu(false);
});
matchMedia("(min-width: 900px)").addEventListener("change", () => setMenu(false));

for (const trigger of document.querySelectorAll("[data-open]")) {
  trigger.addEventListener("click", () => {
    const dialog = document.getElementById(trigger.dataset.open);
    if (navigation.contains(trigger) && navigation.classList.contains("open")) toggle.focus();
    dialog.showModal();
  });
}
for (const dialog of document.querySelectorAll("dialog")) {
  dialog.addEventListener("click", event => {
    if (event.target.closest("a")) dialog.close();
    if (event.target !== dialog) return;
    const rect = dialog.getBoundingClientRect();
    if (event.clientX < rect.left || event.clientX > rect.right ||
        event.clientY < rect.top || event.clientY > rect.bottom) dialog.close();
  });
}

function setupCalculator(calculator) {
  const groups = [...calculator.querySelectorAll("[data-group]")];
  const share = document.getElementById("share-url");
  const status = document.getElementById("copy-status");
  let previousLimit;

  function update(preserveLimit = false) {
    const tariff = calculator.querySelector("input[name=tariff]:checked").value;
    const current = groups.find(group => group.dataset.group === tariff);
    for (const group of groups) {
      group.hidden = group.disabled = group !== current;
    }
    const tiers = [...current.querySelectorAll("input")];
    if (preserveLimit) {
      const match = tiers.find(item => item.value === previousLimit);
      (match || tiers[0]).checked = true;
    }
    const selected = tiers.find(item => item.checked);
    const {name, days, description} = current.dataset;
    const {price, devices} = selected.dataset;
    previousLimit = selected.value;
    const values = {
      name, days, description, limit:previousLimit, total:price,
      choice:name + " · " + devices, caption:days + " доступа за " + price, duration:"За " + days
    };
    for (const [key, value] of Object.entries(values)) {
      for (const el of document.querySelectorAll("[data-" + key + "]:not(fieldset):not(input)")) {
        el.textContent = value;
      }
    }
    const url = new URL("/pricing", location.origin);
    url.searchParams.set("tariff", tariff);
    url.searchParams.set("devices", previousLimit);
    share.value = url.href;
    for (const login of document.querySelectorAll("[data-login]")) login.href = "/login" + url.search;
    share.hidden = true;
    status.textContent = "";
  }
  calculator.addEventListener("change", event => update(event.target.name === "tariff"));
  window.addEventListener("pageshow", () => update());
  update();

  document.getElementById("copy-choice").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(share.value);
      status.textContent = "Ссылка на тариф скопирована.";
    } catch {
      share.hidden = false;
      share.select();
      status.textContent = "Скопируйте выделенную ссылку.";
    }
  });
}

const calculator = document.querySelector(".calculator");
if (calculator) setupCalculator(calculator);
