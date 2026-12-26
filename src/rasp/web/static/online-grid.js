import { btn, dateLabel, el, field, isoDate, link, localDate, monday, names, offsetDays, select } from './online-ui.js';

const views = {
  group: ['Группы', 'Группа', 'groups', 'Все группы'],
  teacher: ['Преподаватели', 'Преподаватель', 'teachers', 'Все преподаватели'],
  room: ['Аудитории', 'Аудитория', 'rooms', 'Все аудитории'],
};

function slotOrder(first, second) {
  return String(first).localeCompare(String(second), 'ru', { numeric: true });
}

function resourceMatches(row, axis, key) {
  return row[axis] === key || (axis === 'room' && row.room2 === key)
    || (axis === 'teacher' && row.committee?.includes(key));
}

export function resourceName(doc, row, attr) {
  const key = row[attr];
  const dict = { group: 'groups', teacher: 'teachers', subject: 'subjects', room: 'rooms', slot: 'slots' }[attr];
  return row[`${attr}_name`] || doc.catalog?.[dict]?.[key] || String(key || '');
}

export function lessonTime(doc, row) {
  return row.starts_at && row.ends_at ? `${row.starts_at}–${row.ends_at}` : resourceName(doc, row, 'slot');
}

function initialState(doc, url, staff) {
  const rows = [...(doc.lessons || []), ...(doc.retakes || [])];
  const practices = doc.practices || doc.practice_schedule || [];
  const dates = [...rows, ...practices].map(row => row.date).filter(Boolean).sort();
  const today = isoDate(new Date());
  const termStart = doc.catalog?.start;
  const termEnd = doc.catalog?.end;
  const within = termStart && termEnd && today >= termStart && today <= termEnd;
  const nearest = dates.find(date => date >= today) || dates.at(-1) || (within ? today : termStart || today);
  const chosen = url.get('week');
  const week = chosen && /^\d{4}-\d{2}-\d{2}$/.test(chosen) && isoDate(localDate(chosen)) === chosen ? chosen : nearest;
  const axis = Object.hasOwn(views, url.get('view')) ? url.get('view') : 'group';
  const catalog = doc.catalog?.[views[axis][2]] || {};
  const candidates = axis === 'group' ? [...rows, ...practices] : rows;
  const defaultResource = candidates.find(row => row[axis] && row.date >= monday(week)
    && row.date <= offsetDays(monday(week), 6))?.[axis];
  const requested = url.get('resource');
  const fallbackGroup = staff && axis === 'group' ? Object.keys(catalog)[0] : '';
  return { week: monday(week), axis, key: requested === '' || Object.hasOwn(catalog, requested)
    ? requested : defaultResource || fallbackGroup || '', layout: url.get('layout') === 'list' ? 'list' : 'grid' };
}

function updateUrl(state) {
  const url = new URL(location.href);
  url.searchParams.set('week', state.week);
  url.searchParams.set('view', state.axis);
  url.searchParams.set('resource', state.key);
  if (state.layout === 'list') url.searchParams.set('layout', state.layout);
  else url.searchParams.delete('layout');
  history.replaceState(null, '', url);
}

function card(doc, row, editable, onLesson, axis) {
  const excursion = row.cancelled && axis === 'group' ? row.excursion : null;
  const control = editable ? { type: 'button', 'data-lesson': row.id, onclick: () => onLesson(row) } : {};
  if (excursion) {
    return el(editable ? 'button' : 'div', { class: 'lesson excursion', ...control },
    el('strong', {}, excursion.title), excursion.place && el('span', {}, excursion.place),
    el('small', {}, `Вместо занятия «${resourceName(doc, row, 'subject')}»`));
  }
  const details = [axis !== 'group' && resourceName(doc, row, 'group'), axis !== 'teacher' && resourceName(doc, row, 'teacher'),
    axis !== 'room' && resourceName(doc, row, 'room')].filter(Boolean);
  if (row.subgroup) details.push(`Подгруппа ${row.subgroup}`);
  if (row.stream) details.push(`Поток ${row.stream}`);
  if (row.mode === 'remote') details.push('Дистанционно');
  if (row.starts_at && row.ends_at && !resourceName(doc, row, 'slot').startsWith(lessonTime(doc, row))) {
    details.push(lessonTime(doc, row));
  }
  if (row.two_rooms && row.room2) {
    if (axis === 'room') details.push(resourceName(doc, row, 'room'));
    details.push(doc.catalog.rooms[row.room2] || row.room2);
  }
  const previous = row.previous && [row.date !== row.previous.date && dateLabel(row.previous.date),
    row.slot !== row.previous.slot && resourceName(doc, row.previous, 'slot'),
    row.teacher !== row.previous.teacher && resourceName(doc, row.previous, 'teacher'),
    row.room !== row.previous.room && resourceName(doc, row.previous, 'room'),
    row.room2 !== row.previous.room2 && doc.catalog.rooms[row.previous.room2]].filter(Boolean).join(' · ');
  return el(editable ? 'button' : 'div', { class: `lesson${row.cancelled ? ' cancelled' : ''}${row.changed ? ' changed' : ''}`, ...control },
  el('strong', {}, resourceName(doc, row, 'subject') || 'Занятие'),
  details.length > 0 && el('span', {}, details.join(' · ')),
  row.cancelled && el('small', {}, 'Отменено'),
  row.kind === 'retake' && el('small', {}, 'Пересдача'),
  !row.cancelled && (row.makeup_date || row.cancellations?.length) &&
    el('small', {}, `Отработка за ${dateLabel(row.makeup_date || row.cancellations.at(-1).date)}`),
  previous && el('small', {}, `Ранее · ${previous}`),
  row.changed && !previous && !row.cancelled && el('small', {}, 'Изменено'),
  editable && row.pinned && el('small', {}, 'Закреплено'));
}

const dayLabels = { closed: 'Закрыт', frozen: 'Заморожен' };

function dayControl(doc, state, day, onDayMode) {
  if (!onDayMode || state.axis !== 'group' || !state.key) return null;
  const entry = doc.rules?.days?.find(rule => rule.group === state.key && rule.day === day);
  const enabled = (day >= (doc.catalog.start || '') && day <= (doc.catalog.end || day))
    || doc.catalog.transferred_days?.includes(day);
  if (!enabled && !entry) return null;
  const label = dayLabels[entry?.mode] || 'Режим дня';
  return btn(label, () => { updateUrl(state); onDayMode(state.key, day); }, 'day-mode',
    { 'aria-label': `${label} · ${dateLabel(day)}`, 'data-mode': entry?.mode });
}

function practiceBadge(doc, row, showGroup) {
  const type = row.kind === 'industrial' ? 'Производственная практика' : 'Учебная практика';
  return el('div', { class: 'practice-badge' }, el('strong', {}, row.title),
    el('small', {}, [type !== row.title && type, showGroup && (doc.catalog.groups[row.group] || row.group),
      row.subgroup && `подгр. ${row.subgroup}`, row.place].filter(Boolean).join(' · ')));
}

function weekTable(doc, state, rows, days, practices, editable, onLesson, onDayMode) {
  const byCell = new Map();
  for (const row of rows) {
    const key = `${row.date}|${row.slot}`;
    if (!byCell.has(key)) byCell.set(key, []);
    byCell.get(key).push(row);
  }
  const availableSlots = new Set(rows.map(row => row.slot));
  const slots = Object.keys(doc.catalog?.slots || {}).filter(slot => availableSlots.has(slot));
  for (const slot of availableSlots) if (!slots.includes(slot)) slots.push(slot);
  slots.sort((a, b) => slotOrder(doc.catalog?.slots?.[a] || a, doc.catalog?.slots?.[b] || b));
  const today = isoDate(new Date());
  const header = el('tr', {}, el('th', { scope: 'col', class: 'slot-heading' }, 'Пара'),
    days.map(day => el('th', { scope: 'col', class: day === today ? 'today' : '' },
      el('span', { class: 'weekday' }, dateLabel(day, { weekday: 'short' })),
      el('time', { datetime: day, 'aria-current': day === today ? 'date' : null },
        dateLabel(day, { day: 'numeric', month: 'short' })),
      day === today && el('span', { class: 'today-label' }, 'Сегодня'), dayControl(doc, state, day, onDayMode))));
  const body = slots.map(slot => el('tr', {}, el('th', { scope: 'row', class: 'slot-heading' }, doc.catalog?.slots?.[slot] || slot || 'Время'),
    days.map(day => el('td', {}, (byCell.get(`${day}|${slot}`) || []).map(row => card(doc, row, editable, onLesson, state.axis))))));
  if (practices.length) body.unshift(el('tr', { class: 'practice-row' }, el('th', { scope: 'row' }, 'Практика'),
    days.map(day => el('td', {}, practices.filter(row => row.date === day)
      .map(row => practiceBadge(doc, row, !state.key))))));
  if (!rows.length && !practices.length) body.push(el('tr', {}, el('td', { colspan: days.length + 1 }, 'Занятий пока нет.')));
  return el('div', { class: 'week-grid', role: 'region', 'aria-label': 'Недельная сетка', tabindex: '0' },
    el('table', {}, el('caption', { class: 'sr-only' }, 'Занятия по дням недели и времени'), el('thead', {}, header), el('tbody', {}, body)));
}

function agenda(doc, state, rows, days, practices, editable, onLesson, onDayMode) {
  const today = isoDate(new Date());
  return el('div', { class: 'agenda' }, days.map(day => {
    const daily = rows.filter(row => row.date === day).sort((a, b) => slotOrder(lessonTime(doc, a), lessonTime(doc, b)));
    const practice = practices.filter(row => row.date === day).map(row => practiceBadge(doc, row, !state.key));
    const dayButton = dayControl(doc, state, day, onDayMode);
    if (!daily.length && !practice.length && !dayButton) return null;
    return el('section', { class: day === today ? 'today' : null }, el('div', { class: 'agenda-heading' },
      el('h3', {}, el('time', { datetime: day, 'aria-current': day === today ? 'date' : null },
        dateLabel(day, { weekday: 'long', day: 'numeric', month: 'long' }))),
      day === today && el('span', { class: 'today-label' }, 'Сегодня'), dayButton), practice, daily.map(row =>
      el('div', { class: 'agenda-item' }, el('span', {}, lessonTime(doc, row)), card(doc, row, editable, onLesson, state.axis))));
  }));
}

export function grid(doc, { editable = false, onLesson, onDayMode, exportUrl, context = '', staff = false } = {}) {
  const wrap = el('section', { class: 'schedule', 'aria-label': 'Расписание на неделю' });
  const state = initialState(doc, new URL(location.href).searchParams, staff);
  const rows = [...(doc.lessons || []), ...(doc.retakes || [])];
  const practices = doc.practices || doc.practice_schedule || [];
  function draw(writeUrl = false) {
    if (writeUrl) updateUrl(state);
    const axis = views[state.axis];
    const choices = names(doc.catalog?.[axis[2]]);
    const known = new Set(choices.map(([code]) => code));
    for (const row of rows) {
      if (row[state.axis] && !known.has(row[state.axis])) {
        known.add(row[state.axis]); choices.push([row[state.axis], resourceName(doc, row, state.axis)]);
      }
    }
    const resource = select([['', axis[3]], ...choices], state.key, { 'aria-label': axis[1] });
    resource.addEventListener('change', () => { state.key = resource.value; draw(true); wrap.querySelector('.resource-filter select').focus(); });
    function changeAxis(key) {
      state.axis = key;
      const candidates = key === 'group' ? [...rows, ...practices] : rows;
      state.key = candidates.find(row => row.date >= state.week && row.date <= offsetDays(state.week, 6) && row[key])?.[key] || '';
      draw(true); wrap.querySelector('[aria-pressed=true]').focus();
    }
    const tabs = el('div', { class: 'segmented', role: 'group', 'aria-label': 'Вид расписания' }, Object.entries(views).map(([key, info]) =>
      el('button', { type: 'button', 'aria-pressed': String(key === state.axis), onclick: () => changeAxis(key) }, info[0])));
    function setWeek(iso, focus) {
      if (!iso) return;
      state.week = monday(iso); draw(true); wrap.querySelector(`[data-focus="${focus}"]`)?.focus();
    }
    const dateInput = el('input', { type: 'date', 'aria-label': 'Перейти к дате', value: state.week, 'data-focus': 'date' });
    dateInput.addEventListener('change', () => setWeek(dateInput.value, 'date'));
    const weekLabel = `${dateLabel(state.week, { day: 'numeric', month: 'short' })} — ${dateLabel(offsetDays(state.week, 6), { day: 'numeric', month: 'long', year: 'numeric' })}`;
    const top = el('div', { class: 'grid-filters' }, tabs, el('div', { class: 'resource-filter' }, field(axis[1], resource)));
    const layout = el('div', { class: 'segmented layout-switch', role: 'group', 'aria-label': 'Формат расписания' },
      [['grid', 'Сетка'], ['list', 'Список']].map(([key, label]) => el('button', {
        type: 'button', 'aria-pressed': String(key === state.layout), 'data-focus': key,
        onclick: () => {
          state.layout = key;
          draw(true);
          wrap.querySelector(`[data-focus="${key}"]`).focus();
        },
      }, label)));
    const dateControls = el('div', { class: 'week-navigation' },
      btn('‹', () => setWeek(offsetDays(state.week, -7), 'back'), 'arrow', { 'aria-label': 'Предыдущая неделя', 'data-focus': 'back' }),
      dateInput, btn('›', () => setWeek(offsetDays(state.week, 7), 'forward'), 'arrow', { 'aria-label': 'Следующая неделя', 'data-focus': 'forward' }));
    const controls = el('div', { class: 'week-tools' },
      el('div', {}, el('h2', {}, weekLabel), el('p', { class: 'print-context' },
        [context, state.key ? (doc.catalog?.[axis[2]]?.[state.key] || state.key) : axis[3]].filter(Boolean).join(' · '))),
      el('div', { class: 'week-actions' }, layout, btn('Сегодня', () => setWeek(isoDate(new Date()), 'today'),
        'secondary', { 'data-focus': 'today' }), dateControls));
    const days = Array.from({ length: 7 }, (_, index) => offsetDays(state.week, index));
    const visible = rows.filter(row => row.date >= days[0] && row.date <= days[6]
      && (!state.key || resourceMatches(row, state.axis, state.key)));
    const visiblePractice = state.axis === 'group' ? practices.filter(row => row.date >= days[0]
      && row.date <= days[6] && (!state.key || row.group === state.key)) : [];
    if (!onDayMode && ![...visible, ...visiblePractice].some(row => row.date === days[6])) days.pop();
    const content = visible.length || visiblePractice.length || (onDayMode && state.axis === 'group' && state.key)
      ? [weekTable(doc, state, visible, days, visiblePractice, editable, onLesson, onDayMode),
        agenda(doc, state, visible, days, visiblePractice, editable, onLesson, onDayMode)] :
      el('div', { class: 'inline-empty' }, el('strong', {}, 'На этой неделе занятий нет'),
        el('p', {}, 'Выберите другую неделю или измените фильтр.'));
    wrap.dataset.layout = state.layout;
    wrap.replaceChildren(top, controls, ...[content].flat(), exportUrl ? el('div', { class: 'grid-foot' },
      link('Скачать расписание в Excel', exportUrl, 'text'), btn('Распечатать неделю', () => window.print(), 'text')) : '');
  }
  draw();
  return wrap;
}
