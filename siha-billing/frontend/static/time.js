// Instants cross the API with an offset. Calendar labels are never parsed as instants.
window.ImperiaTime = (() => {
  const local = Intl.DateTimeFormat().resolvedOptions().timeZone || '';
  let zone = local || 'UTC';
  const formats = new Map();
  function format(value, kind='full') {
    if (!value) return '—';
    const instant = new Date(value);
    if (!Number.isFinite(+instant) || (typeof value === 'string' && !/(Z|[+-]\d\d:\d\d)$/.test(value))) {
      console.warn('Некорректная метка времени в ответе API');
      return '—';
    }
    if (!formats.has(kind)) {
      const opts = {timeZone: zone};
      if (kind !== 'time') Object.assign(opts, {year:'numeric', month:'2-digit', day:'2-digit'});
      if (kind !== 'date') Object.assign(opts, {hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23'});
      formats.set(kind, new Intl.DateTimeFormat('ru-RU', opts));
    }
    return formats.get(kind).format(instant);
  }
  function accept(result) {
    if (result.effective_tz && result.effective_tz !== zone) {
      zone = result.effective_tz;
      formats.clear();
    }
    if (result.tz_warning) {
      let warning = document.getElementById('clock-warning');
      if (!warning) {
        warning = document.createElement('div');
        warning.id = 'clock-warning';
        warning.setAttribute('role','alert');
        document.body.prepend(warning);
      }
      warning.textContent = result.tz_warning;
    }
    return result;
  }
  function input(d) {
    const shift = zone === 'UTC' ? 0 : d.getTimezoneOffset() * 60000;
    return new Date(+d - shift).toISOString().slice(0,16);
  }
  function instant(raw) {
    if (!raw) return '';
    const first = new Date(raw + (zone === 'UTC' ? 'Z' : ''));
    if (!Number.isFinite(+first) || input(first) !== raw.slice(0,16)) {
      throw new RangeError('Это время не существует в вашем часовом поясе.');
    }
    if (zone !== 'UTC') {
      const next = new Date(+first + 86400000);
      const diff = (next.getTimezoneOffset() - first.getTimezoneOffset()) * 60000;
      const second = new Date(+first + diff);
      if (diff > 0 && input(second) === input(first) &&
          !confirm('Время встречается дважды. ОК — первое вхождение, Отмена — второе.')) {
        return second.toISOString();
      }
    }
    return first.toISOString();
  }
  function nextDay(date) {
    const d = new Date(date + 'T00:00:00Z');
    d.setUTCDate(d.getUTCDate()+1);
    return d.toISOString().slice(0,10);
  }
  function day(value) {
    const label = format(value,'date');
    return label === format(new Date(),'date') ? 'Сегодня' : label;
  }
  return {format, day, input, instant, nextDay, accept, tz:local, query:'tz='+encodeURIComponent(local)};
})();
