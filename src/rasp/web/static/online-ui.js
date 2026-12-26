const base = '/api/online';

export class ApiError extends Error {
  constructor(message, status, payload) {
    super(message);
    this.status = status;
    this.payload = payload;
  }
}

export async function api(path, method = 'GET', body) {
  let response;
  try {
    const raw = body instanceof Blob;
    response = await fetch(`${base}${path}`, {
      method,
      credentials: 'same-origin',
      headers: body === undefined ? {} :
        { 'Content-Type': raw ? (body.type || 'application/octet-stream') : 'application/json' },
      body: raw || body === undefined ? body : JSON.stringify(body),
    });
  } catch {
    throw new ApiError('Нет связи с сервером. Проверьте подключение и повторите попытку.', 0);
  }
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = payload.detail;
    const message = payload.error?.message || detail?.message ||
      (typeof detail === 'string' ? detail : null) || payload.message;
    throw new ApiError(message || `Сервер отклонил запрос (код ${response.status}).`, response.status, payload);
  }
  return payload;
}

export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === 'class') node.className = value;
    else if (key.startsWith('on') && typeof value === 'function') node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? '' : String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child !== null && child !== undefined && child !== false) node.append(child);
  }
  return node;
}

export function btn(label, action, kind = 'secondary', attrs = {}) {
  return el('button', { type: 'button', class: `btn ${kind}`, onclick: action, ...attrs }, label);
}

export function link(label, href, kind = 'secondary') {
  return el('a', { class: `btn ${kind}`, href }, label);
}

export function field(caption, input, hint) {
  return el('label', { class: 'field' }, el('span', {}, caption), input, hint && el('small', {}, hint));
}

export function select(entries, current, attrs = {}) {
  const node = el('select', attrs, entries.map(([value, name]) => el('option', { value }, name)));
  if (current != null) node.value = String(current);
  return node;
}

export function names(map = {}) {
  return Object.entries(map).sort((a, b) => String(a[1]).localeCompare(String(b[1]), 'ru', { numeric: true }));
}

export function subgroupOptions(doc, group) {
  const declared = doc.catalog.group_subgroups?.[group] || 1;
  const known = new Set((doc.lessons || []).filter(row => row.group === group && row.subgroup).map(row => row.subgroup));
  if (declared > 1) {
    for (let index = 1; known.size < declared; index++) known.add(String(index));
  }
  return [['', 'Вся группа'], ...[...known].sort((a, b) => a.localeCompare(b, 'ru', { numeric: true }))
    .map(code => [code, `Подгруппа ${code}`])];
}

export function empty(title, text, action) {
  return el('section', { class: 'empty' }, el('div', { class: 'calendar-icon', 'aria-hidden': 'true' }, el('i')),
    el('h2', {}, title), el('p', {}, text), action);
}

export function heading(title, description, actions) {
  return el('div', { class: 'page-heading' }, el('div', {}, el('h1', {}, title), description && el('p', {}, description)),
    actions && el('div', { class: 'actions' }, actions));
}

export function notify(message = '', kind = 'info') {
  const region = document.querySelector('#notice');
  region.className = message ? `notice ${kind}` : '';
  region.replaceChildren(message);
}

export function formError(form, error) {
  const node = form.querySelector('[data-error]');
  node.textContent = error.message || String(error);
  node.hidden = false;
  node.focus();
}

export function errorSlot() {
  return el('p', { class: 'form-error', role: 'alert', tabindex: '-1', 'data-error': '', hidden: true });
}

export function dialog(title, ...children) {
  const node = document.querySelector('#modal');
  if (node.open) node.close();
  const header = el('div', { class: 'dialog-heading' }, el('h2', { id: 'dialog-title' }, title),
    btn('Закрыть', () => node.close(), 'text'));
  node.replaceChildren(header, ...children);
  node.showModal();
  return node;
}

export function submitForm(form, fn) {
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const submit = form.querySelector('[type=submit]');
    if (submit.disabled) return;
    submit.disabled = true;
    const error = form.querySelector('[data-error]');
    if (error) error.hidden = true;
    try { await fn(); } catch (problem) { formError(form, problem); }
    finally { submit.disabled = false; }
  });
  return form;
}

export function submit(text) {
  return el('button', { type: 'submit', class: 'btn primary' }, text);
}

export function localDate(iso) {
  const [year, month, day] = iso.split('-').map(Number);
  return new Date(year, month - 1, day, 12);
}

export function isoDate(date) {
  return [date.getFullYear(), String(date.getMonth() + 1).padStart(2, '0'), String(date.getDate()).padStart(2, '0')].join('-');
}

export function offsetDays(iso, offset) {
  const date = localDate(iso);
  date.setDate(date.getDate() + offset);
  return isoDate(date);
}

export function monday(iso) {
  return offsetDays(iso, -(localDate(iso).getDay() + 6) % 7);
}

export function dateLabel(iso, opts = { day: 'numeric', month: 'long' }) {
  return localDate(iso).toLocaleDateString('ru-RU', opts);
}

export function stamp(value) {
  if (!value) return '';
  const date = new Date(value);
  return isNaN(date) ? String(value) : date.toLocaleString('ru-RU', { dateStyle: 'short', timeStyle: 'short' });
}
