// Opt in with data-admin-help on a label + control wrapper or fieldset.
// Use AdminHelp.init(fragment) for dynamic markup or AdminHelp.field() for new controls.
window.AdminHelp = (() => {
  const delay = 275, gap = 8, margin = 12;
  const tip = document.createElement('div');
  tip.className = 'admin-tooltip';
  tip.id = 'admin-tooltip';
  tip.setAttribute('role', 'tooltip');
  if (tip.showPopover) tip.popover = 'manual';
  const initialized = new WeakSet();
  let serial = 0, pending, timer, active;

  function close() {
    clearTimeout(timer);
    pending = null;
    if (!active) return;
    active.button.setAttribute('aria-expanded', 'false');
    tip.remove();
    active = null;
  }

  const clamp = (value, min, max) => Math.max(min, Math.min(value, max));

  function position() {
    if (!active) return;
    const {button, control} = active;
    const rect = button.getBoundingClientRect();
    active.rect = rect;
    const view = window.visualViewport;
    const left = (view?.offsetLeft ?? 0) + margin;
    const top = (view?.offsetTop ?? 0) + margin;
    const right = left + (view?.width ?? document.documentElement.clientWidth) - 2 * margin;
    const bottom = top + (view?.height ?? window.innerHeight) - 2 * margin;
    if (!button.getClientRects().length || rect.bottom <= top - margin || rect.top >= bottom + margin) {
      return close();
    }
    tip.style.maxWidth = Math.max(0, Math.min(340, right - left)) + 'px';
    tip.style.maxHeight = Math.max(0, bottom - top) + 'px';
    const {width, height} = tip.getBoundingClientRect();

    // Aim at the trigger, but reserve space for both the trigger and its control.
    const field = control.getClientRects().length ? control.getBoundingClientRect() : rect;
    const before = Math.min(rect.top, field.top) - gap;
    const after = Math.max(rect.bottom, field.bottom) + gap;
    const start = Math.min(rect.left, field.left) - gap;
    const end = Math.max(rect.right, field.right) + gap;
    const x = rect.left + (rect.width - width) / 2;
    const y = rect.top + (rect.height - height) / 2;
    const placements = [
      {x, y:before - height, room:(before - top) / height},
      {x, y:after, room:(bottom - after) / height},
      {x:end, y, room:(right - end) / width},
      {x:start - width, y, room:(start - left) / width}
    ];
    // First fit wins. If none fits, expose the largest fraction outside the field.
    const best = placements.find(p => p.room >= 1) ||
      placements.reduce((a,b) => a.room >= b.room ? a : b);
    tip.style.left = clamp(best.x, left, right - width) + 'px';
    tip.style.top = clamp(best.y, top, bottom - height) + 'px';
  }

  function show(entry, pinned) {
    close();
    const {button} = entry;
    if (!button.isConnected || !button.getClientRects().length) return;
    active = {...entry, pinned};
    tip.textContent = entry.text;
    tip.style.pointerEvents = pinned ? 'auto' : 'none';
    // Keep the tip accessible even when the page outside a modal is inert.
    (button.closest('dialog[open]') || document.body).append(tip);
    tip.showPopover?.();
    position();
    if (active) button.setAttribute('aria-expanded', 'true');
  }

  function mount(box, text = box.dataset.adminHelp) {
    if (initialized.has(box)) return;
    const caption = box.querySelector(':scope > :is(label,legend,[role=switch])');
    if (!caption || !text?.trim()) {
      console.error('Укажите подпись и текст подсказки для поля настроек.', box.id);
      return;
    }
    initialized.add(box);
    const button = document.createElement('button');
    const name = caption.getAttribute('aria-label') || caption.textContent.trim();
    button.type = 'button';
    button.className = 'admin-help-button';
    button.textContent = '?';
    button.setAttribute('aria-label', 'Подсказка — ' + name);
    button.setAttribute('aria-expanded', 'false');
    const description = document.createElement('span');
    description.hidden = true;
    description.id = 'admin-help-text-' + (++serial);
    description.textContent = text;
    const control = caption.control || (caption.htmlFor ? box.querySelector('input,select,textarea') : null) || (caption.matches('[role=switch]') ? caption : box);
    for (const el of [control, button]) {
      el.setAttribute('aria-describedby', [el.getAttribute('aria-describedby'), description.id].filter(Boolean).join(' '));
    }
    if (caption.tagName === 'LEGEND') caption.append(button);
    else caption.after(button);
    box.append(description);
    const entry = {button, text, control};
    button.addEventListener('pointerenter', event => {
      if (event.pointerType !== 'mouse' || active?.pinned) return;
      close();
      pending = button;
      timer = setTimeout(() => show(entry, false), delay);
    });
    button.addEventListener('pointerleave', () => {
      if (pending === button || (active?.button === button && !active.pinned)) close();
    });
    button.addEventListener('click', () => {
      if (active?.button === button && active.pinned) close();
      else show(entry, true);
    });
  }

  function field(name, control, text) {
    const box = document.createElement('div'), label = document.createElement('label');
    control.id ||= 'admin-help-field-' + (++serial);
    label.htmlFor = control.id;
    if (control.type === 'checkbox') label.append(control);
    label.append(name);
    box.append(label);
    if (!control.parentNode) box.append(control);
    mount(box, text);
    return box;
  }
  function init(root = document) {
    root.querySelectorAll('[data-admin-help]').forEach(box => mount(box));
  }
  document.addEventListener('pointerdown', event => {
    if (!active?.button.contains(event.target) && !tip.contains(event.target)) close();
  }, true);
  function dismissOnInput(event) {
    if ((active || pending) && event.target.matches('input,select,textarea,[contenteditable=true]')) close();
  }
  document.addEventListener('focusin', dismissOnInput, true);
  document.addEventListener('input', dismissOnInput, true);
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && active) {
      event.preventDefault();
      event.stopPropagation();
      close();
    } else if (event.key === 'Tab' || pending) close();
  }, true);
  document.addEventListener('scroll', event => {
    if (!active || event.target === tip) return;
    // A scroll event queued before the click can arrive after the tip has opened.
    const rect = active.button.getBoundingClientRect();
    if (rect.top !== active.rect.top || rect.left !== active.rect.left) close();
  }, true);
  document.addEventListener('close', event => {
    if (event.target.contains(active?.button || pending)) close();
  }, true);
  window.addEventListener('resize', position);
  window.visualViewport?.addEventListener('resize', position);
  window.visualViewport?.addEventListener('scroll', position);
  init();
  return {init, mount, field, close};
})();
