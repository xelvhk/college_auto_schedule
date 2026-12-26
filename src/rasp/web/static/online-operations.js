import {
  api, btn, dateLabel, dialog, el, errorSlot, field, isoDate, names, select, subgroupOptions, submit, submitForm,
} from './online-ui.js';
import { workloadEntries } from './online-rules.js';

export function excursionDialog(doc, row, onSaved) {
  const title = el('input', { required: true, maxlength: 255, value: row.excursion?.title || 'Экскурсия' });
  const place = el('input', { maxlength: 255, value: row.excursion?.place });
  const reason = el('input', { required: true, maxlength: 500, value: row.reason || 'Экскурсия вместо пары' });
  const form = el('form', {},
    el('p', { class: 'muted' }, `${row.group} · ${dateLabel(row.date)} · ${row.subject_name}`),
    field('Название экскурсии', title), field('Место экскурсии', place), field('Причина для журнала', reason),
    el('p', {}, 'Аудитория и преподаватель освободятся. Учебные часы вернутся после назначения отработки.'),
    errorSlot(), el('div', { class: 'actions' }, submit('Сохранить экскурсию'),
      row.excursion && btn('Убрать экскурсию', () => save(false).catch(error => {
        const node = form.querySelector('[data-error]');
        node.hidden = false;
        node.textContent = error.message;
      }), 'text')));
  const modal = dialog('Экскурсия вместо пары', form);
  let saving = false;
  async function save(present) {
    if (saving || !form.reportValidity()) return;
    saving = true;
    try {
      const updated = await api(`/drafts/${doc.id}/lessons/${encodeURIComponent(row.id)}`, 'PATCH', {
        revision: doc.revision, changes: { cancelled: true,
          excursion: present ? { title: title.value.trim(), place: place.value.trim() || null } : null },
        reason: reason.value.trim(),
      });
      modal.close();
      onSaved(updated, present ? 'Экскурсия сохранена. Пара в очереди отработки.' : 'Экскурсия убрана. Отмена занятия сохранена.');
    } finally {
      saving = false;
    }
  }
  submitForm(form, () => save(true));
}

export function retakeDialog(doc, row, onSaved) {
  const path = `/drafts/${doc.id}/retakes`;
  const workload = select([['', 'Выберите нагрузку'], ...workloadEntries(doc)], row?.workload_code || '', { required: true });
  const groupOf = () => doc.catalog.workloads?.[workload.value]?.group
    || doc.lessons.find(item => item.workload_code === workload.value)?.group;
  const subgroup = select(subgroupOptions(doc, groupOf()), row?.subgroup || '');
  const teacher = select([['', 'Выберите преподавателя'], ...names(doc.catalog.teachers)], row?.teacher || '', { required: true });
  const room = select([['', 'Выберите аудиторию'], ...names(doc.catalog.rooms)], row?.room || '', { required: true });
  const day = el('input', { type: 'date', required: true,
    value: row?.date || new URL(location.href).searchParams.get('week') || doc.catalog.start || isoDate(new Date()) });
  const hours = el('input', { type: 'number', required: true, min: 1, max: 8, value: row?.hours || 1 });
  const slot = select([['', 'Подберите время']], '', { required: true });
  const find = btn('Найти время пересдачи', () => void findSlots());
  const form = el('form', {}, field('Дисциплина и группа', workload), field('Подгруппа', subgroup),
    el('div', { class: 'form-row' }, field('Преподаватель', teacher), field('Аудитория', room)),
    el('div', { class: 'form-row' }, field('Дата пересдачи', day), field('Академические часы', hours)),
    find, field('Время пересдачи', slot), errorSlot(),
    el('div', { class: 'actions' }, submit('Сохранить пересдачу'), row && btn('Удалить пересдачу', confirmRemove, 'danger')));
  const modal = dialog(row ? 'Изменить пересдачу' : 'Назначить пересдачу', form);
  let sequence = 0;
  let slotValue = row?.slot || '';
  if (slotValue) slot.append(el('option', { value: slotValue }, `${row.starts_at}–${row.ends_at}`));
  slot.value = slotValue;
  function reset() {
    sequence++;
    slotValue = '';
    slot.replaceChildren(el('option', { value: '' }, 'Подберите время'));
    find.disabled = false;
  }
  workload.addEventListener('change', () => {
    const source = doc.lessons.find(item => item.workload_code === workload.value);
    subgroup.replaceChildren(...subgroupOptions(doc, groupOf())
      .map(([value, title]) => el('option', { value }, title)));
    subgroup.value = source?.subgroup || '';
    subgroup.disabled = Boolean(source?.subgroup);
    if (source?.teacher) teacher.value = source.teacher;
    reset();
  });
  const source = doc.lessons.find(item => item.workload_code === workload.value);
  if (source?.subgroup) subgroup.disabled = true;
  for (const control of [subgroup, teacher, room, day, hours]) control.addEventListener('change', reset);
  const fields = () => ({ workload: workload.value, date: day.value, room: room.value, teacher: teacher.value,
    hours: Number(hours.value), subgroup: subgroup.value || null });
  async function findSlots() {
    if (![workload, teacher, room, day, hours].every(control => control.reportValidity())) return;
    const token = ++sequence;
    const error = form.querySelector('[data-error]');
    error.hidden = true;
    find.disabled = true;
    try {
      const query = new URLSearchParams(Object.entries(fields()).filter(([, value]) => value != null));
      if (row) query.set('retake_id', row.id);
      const { options } = await api(`${path}/options?${query}`);
      if (token !== sequence || !modal.open) return;
      slot.replaceChildren(el('option', { value: '' }, options.length ? 'Выберите время' : 'Нет свободного времени'),
        ...options.map(item => el('option', { value: item.slot }, `${item.starts_at}–${item.ends_at}`)));
      if (options.some(item => item.slot === slotValue)) slot.value = slotValue;
    } catch (problem) {
      if (token === sequence) {
        error.textContent = problem.message;
        error.hidden = false;
      }
    } finally {
      if (token === sequence) find.disabled = false;
    }
  }
  function confirmRemove() {
    const confirmation = el('form', {}, el('p', {}, 'Дата и аудитория освободятся после публикации правок.'),
      errorSlot(), submit('Подтвердить удаление'));
    modal.close();
    const confirmModal = dialog('Удалить пересдачу', confirmation);
    submitForm(confirmation, async () => {
      const result = await api(`${path}/${row.id}`, 'DELETE', { revision: doc.revision });
      confirmModal.close();
      onSaved(result, 'Пересдача удалена из черновика.');
    });
  }
  submitForm(form, async () => {
    const result = await api(row ? `${path}/${row.id}` : path, row ? 'PATCH' : 'POST',
      { revision: doc.revision, retake: { ...fields(), slot: slot.value } });
    modal.close();
    onSaved(result, 'Пересдача сохранена.');
  });
}

export function operationsQueue(doc, openMakeup) {
  const rows = doc.lessons.filter(row => row.cancelled);
  if (!rows.length) return null;
  return el('section', { class: 'panel' }, el('h2', {}, `К отработке · ${rows.length}`),
    el('ul', { class: 'records' }, rows.map(row => el('li', {},
      el('div', {}, el('strong', {}, row.subject_name),
        el('small', {}, [row.group, dateLabel(row.date), `${row.hours} ак. ч.`, row.excursion?.title].filter(Boolean).join(' · '))),
      btn('Назначить отработку', () => openMakeup(row))))));
}
