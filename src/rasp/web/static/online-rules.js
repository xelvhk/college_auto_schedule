import { api, btn, dateLabel, dialog, el, errorSlot, field, monday, names, select, subgroupOptions,
  submit, submitForm } from './online-ui.js';

function control(type, attrs) {
  return el('input', { type, ...attrs });
}

function explainedCheckbox(id, input, label, explanation) {
  const hint = `rule-hint-${id}`;
  input.setAttribute('aria-describedby', hint);
  return el('div', { class: 'explained-rule' }, el('label', { class: 'checkbox' }, input, label),
    el('small', { id: hint }, explanation));
}

export function workloadEntries(doc, kind) {
  const values = new Map(Object.entries(doc.catalog.workloads || {}));
  if (!values.size) {
    for (const row of doc.lessons) {
      if (!values.has(row.workload_code)) values.set(row.workload_code, {
        group: row.group, subgroup: row.subgroup, subject: row.subject_name, kind: row.kind, hours: 0,
      });
      values.get(row.workload_code).hours += row.hours;
    }
  }
  return [...values].filter(([, row]) => !kind || kind.includes(row.kind)).map(([code, row]) => [
    code, [code, row.group, row.subgroup && `подгр. ${row.subgroup}`, row.subject, `${row.hours} ак. ч.`].filter(Boolean).join(' · '),
  ]);
}

function rowsEditor(title, description, initial, make, addLabel) {
  const list = el('div', { class: 'rules-entries' });
  const rows = new Map();
  function add(data) {
    const row = make(data);
    const item = el('div', { class: 'rule-entry' }, row.view,
      btn('Удалить', () => { rows.delete(item); item.remove(); }, 'text', { 'aria-label': `Удалить строку «${title}»` }));
    rows.set(item, row.read);
    list.append(item);
    return item;
  }
  initial.forEach(add);
  const addButton = btn(addLabel, () => {
    const item = add({});
    item.querySelector('input, select, textarea')?.focus();
  });
  return {
    node: el('details', { class: 'rule-section', open: initial.length > 0 },
      el('summary', {}, title), el('p', {}, description), list, addButton),
    read: () => [...rows.values()].map(read => read()),
    replace(predicate, replacements) {
      for (const [item, read] of rows) {
        if (predicate(read())) {
          rows.delete(item);
          item.remove();
        }
      }
      replacements.forEach(add);
    },
  };
}

function participants(entries, values, min, label) {
  const list = el('div', { class: 'rule-participants' });
  const inputs = new Map();
  function add(value, focus = false) {
    const picker = select([['', 'Выберите из списка'], ...entries], value || '', { required: true });
    const row = el('div', { class: 'form-row' }, field(label, picker), btn('Убрать', () => {
      if (inputs.size > min) {
        inputs.delete(row);
        row.remove();
      }
    }, 'text'));
    inputs.set(row, picker);
    list.append(row);
    if (focus) picker.focus();
  }
  values.forEach(value => add(value));
  for (let count = values.length; count < min; count++) add('');
  const canAdd = btn('Добавить участника', () => add('', true), 'text');
  return { view: el('div', {}, list, canAdd), read: () => [...inputs.values()].map(input => input.value) };
}

export function rulesDialog(doc, onSaved) {
  const rules = doc.rules || {};
  const allLoads = workloadEntries(doc);
  const exams = workloadEntries(doc, ['exam', 'credit']);
  const practices = workloadEntries(doc, ['practice']);
  const subgroups = new Set(doc.lessons.filter(row => row.subgroup).map(row => row.workload_code));
  const linkable = allLoads.filter(([key]) => subgroups.has(key));
  const teachers = names(doc.catalog.teachers);
  const firstWeek = doc.catalog.start ? monday(doc.catalog.start) : '';
  const loads = (entries, value) => select([['', 'Выберите нагрузку'], ...entries], value || '', { required: true });
  const number = (min, max, value, step = 1) => control('number', { min, max, value, step, required: true });

  const weeklyRecords = Object.entries(rules.weekly || {});
  const selectWorkload = weeklyRecords.length > 10;
  const suggestLoad = loads(allLoads, selectWorkload ? weeklyRecords[0][0] : '');
  const savedWeekly = new Map(weeklyRecords.map(([code, cells]) => [code, cells.map(cell => ({ ...cell, workload: code }))]));
  let visibleLoad = suggestLoad.value;
  const weekly = rowsEditor('Недельный график', 'Например, для нагрузки в 6 часов укажите 2 часа на первой неделе и 4 на второй. Неделю обозначайте датой её понедельника.',
    selectWorkload ? savedWeekly.get(visibleLoad) : [...savedWeekly.values()].flat(),
    (data) => {
      const workload = selectWorkload ? null : loads(allLoads, data.workload);
      const week = control('date', { required: true, value: data.week || firstWeek });
      const hours = number(1, 500, data.hours ?? 2);
      return { view: el('div', { class: 'rule-fields' }, workload && field('Нагрузка', workload), field('Понедельник', week),
        field('Академические часы', hours)),
      read: () => ({ workload: workload?.value || visibleLoad, week: week.value, hours: Number(hours.value) }) };
    }, 'Добавить неделю');
  if (!selectWorkload) suggestLoad.required = false;
  if (selectWorkload) suggestLoad.addEventListener('change', () => {
    if (!suggestLoad.value) {
      suggestLoad.value = visibleLoad;
      return;
    }
    savedWeekly.set(visibleLoad, weekly.read());
    visibleLoad = suggestLoad.value;
    weekly.replace(() => true, savedWeekly.get(visibleLoad) || []);
  });
  const suggestionStatus = el('p', { role: 'status' });
  const suggest = btn('Предложить график', async () => {
    if (!suggestLoad.value) {
      suggestLoad.focus();
      return;
    }
    const workload = suggestLoad.value;
    suggest.disabled = true;
    try {
      const { weekly: proposed } = await api(`/drafts/${doc.id}/week-suggestion?workload=${encodeURIComponent(workload)}`);
      const updated = proposed.map(row => ({ ...row, workload }));
      if (selectWorkload && visibleLoad !== workload) savedWeekly.set(workload, updated);
      else weekly.replace(row => row.workload === workload, updated);
      suggestionStatus.textContent = 'График заполнен. Проверьте числа перед сохранением.';
    } catch (error) {
      suggestionStatus.textContent = error.message;
    } finally {
      suggest.disabled = false;
    }
  });
  weekly.node.append(el('div', { class: 'rule-sport' }, el('div', { class: 'actions' },
    field('Нагрузка для подсказки', suggestLoad), suggest), suggestionStatus));

  const inPerson = rowsEditor('Очные связки', 'Например, обе подгруппы занимаются второй парой. У каждой свой преподаватель и своя аудитория.',
    rules.in_person || [], data => {
      const members = participants(linkable, data.workloads || [], 2, 'Подгрупповая нагрузка');
      return { view: members.view, read: () => ({ workloads: members.read() }) };
    }, 'Добавить очную связку');

  const remote = rowsEditor('Дистанционные связки', 'Совместимые практики одного преподавателя проходят вместе без аудитории. Укажите число общих занятий или долю совпадающих занятий.',
    rules.remote || [], data => {
      const members = participants(practices, data.workloads || [], 2, 'Практическая нагрузка');
      const basis = select([['meetings', 'Число занятий'], ['percent', 'Процент']], data.percent == null ? 'meetings' : 'percent');
      const amount = number(0, basis.value === 'percent' ? 100 : 10000, data.meetings ?? data.percent ?? 1);
      basis.addEventListener('change', () => { amount.max = basis.value === 'percent' ? 100 : 10000; });
      return { view: el('div', {}, members.view, el('div', { class: 'form-row' }, field('Как считать', basis), field('Значение', amount))),
        read: () => ({ workloads: members.read(), [basis.value]: Number(amount.value) }) };
    }, 'Добавить ДО-связку');
  const remoteCodes = el('textarea', { rows: 4 }, (rules.remote_workloads || []).join('\n'));
  const remoteOnly = el('details', { class: 'rule-section' }, el('summary', {}, 'Отдельные дистанционные занятия'),
    field('Коды нагрузок', remoteCodes, 'Укажите один код нагрузки на строку. Такие занятия проходят без аудитории.'));

  const streams = rowsEditor('Учебные потоки', 'Группы одновременно занимаются с одним преподавателем в общей аудитории.',
    rules.streams || [], data => {
      const members = participants(allLoads, data.workloads || [], 2, 'Строка нагрузки');
      return { view: members.view, read: () => ({ workloads: members.read() }) };
    }, 'Добавить поток');

  const daily = rowsEditor('Дневная нагрузка', 'Минимум — ориентир для расчёта, максимум — предел для группы или подгруппы. Два академических часа составляют одну пару.',
    rules.daily || [], data => {
      const course = number(1, 6, data.course ?? 1);
      const base = select([['9', 'После 9 класса'], ['11', 'После 11 класса']], data.program_base ?? '9');
      const min = number(0, 5, data.min_pairs ?? 0, '0.5');
      const max = number(0.5, 5, data.max_pairs ?? 5, '0.5');
      const extra = control('checkbox', { checked: data.physical_education_extra });
      return { view: el('div', {}, el('div', { class: 'rule-fields' }, field('Курс', course), field('База поступления', base),
        field('Минимум пар', min), field('Максимум пар', max)),
        el('label', { class: 'checkbox' }, extra, 'Добавить пару в день с физкультурой, всего до пяти пар')),
      read: () => ({ course: Number(course.value), program_base: base.value, min_pairs: Number(min.value),
        max_pairs: Number(max.value), physical_education_extra: extra.checked }) };
    }, 'Добавить лимит');
  const sport = participants(names(doc.catalog.subjects), rules.physical_education_subjects || [], 0, 'Дисциплина физкультуры');
  daily.node.append(el('div', { class: 'rule-sport' }, el('h3', {}, 'Дисциплины для дополнительной пары'), sport.view));

  const examsEditor = rowsEditor('Аттестация', 'Для выбранного экзамена или зачёта резервируются две разные аудитории. При необходимости добавьте членов комиссии.',
    rules.assessments || [], data => {
      const workload = loads(exams, data.workload);
      const committee = participants(teachers, data.committee || [], 0, 'Член комиссии');
      return { view: el('div', {}, field('Экзамен или зачёт', workload), committee.view),
        read: () => ({ workload: workload.value, committee: committee.read() }) };
    }, 'Добавить аттестацию');
  const shifts = (doc.catalog.shifts || []).map(code => [code, code]);
  const commonShift = select([['', 'Смены без привязки к корпусу'], ...shifts], rules.default_shift || '');
  const weekdays = [['', 'Все дни'], ['0', 'Понедельник'], ['1', 'Вторник'], ['2', 'Среда'], ['3', 'Четверг'],
    ['4', 'Пятница'], ['5', 'Суббота'], ['6', 'Воскресенье']];
  const bells = rowsEditor('Звонки по корпусам',
    'Привяжите смены из сетки звонков к корпусам. Для отдельных дней и чётности недели можно выбрать свою смену.',
    rules.bells || [], data => {
      const building = select([['', 'Выберите корпус'], ...names(doc.catalog.buildings)], data.building || '',
        { required: true, 'aria-label': 'Корпус' });
      const shift = select([['', 'Выберите смену'], ...shifts], data.shift || '', { required: true });
      const weekday = select(weekdays, data.weekday ?? '');
      const parity = select([['all', 'Все недели'], ['odd', 'Нечётная'], ['even', 'Чётная']], data.parity || 'all');
      return { view: el('div', { class: 'rule-fields' }, field('Корпус', building), field('Смена корпуса', shift),
        field('День недели', weekday), field('Тип недели', parity)),
      read: () => ({ building: building.value, shift: shift.value,
        weekday: weekday.value === '' ? null : Number(weekday.value), parity: parity.value }) };
    }, 'Добавить звонки корпуса');
  bells.node.append(el('div', { class: 'rule-sport' }, field('Общая смена', commonShift)));
  const groupWindows = control('checkbox', { checked: rules.no_group_windows });
  const teacherWindows = control('checkbox', { checked: rules.no_teacher_windows });
  const lectureOrder = control('checkbox', { checked: rules.lecture_before_practice });
  const timing = el('details', { class: 'rule-section', open: rules.no_group_windows || rules.no_teacher_windows || rules.lecture_before_practice },
    el('summary', {}, 'Окна и порядок занятий'),
    el('p', {}, 'Генератор соблюдает выбранные условия. Ручные отклонения видны в проверке расписания.'),
    explainedCheckbox('group-windows', groupWindows, 'Запретить новые окна у групп и подгрупп',
      'Генератор избегает пустых пар между занятиями. Например, после первой пары сразу ставит вторую.'),
    explainedCheckbox('teacher-windows', teacherWindows, 'Запретить новые окна у преподавателей',
      'Генератор избегает пустых пар между занятиями преподавателя в один день, в том числе у разных групп.'),
    explainedCheckbox('lecture-first', lectureOrder, 'Практические и лабораторные занятия после первой лекции',
      'Если в нагрузке есть лекции по дисциплине, практические и лабораторные занятия той же группы или подгруппы начнутся после первой лекции.'),
  );

  const form = el('form', { class: 'rules-form' }, bells.node, timing, weekly.node, inPerson.node, remote.node, remoteOnly,
    streams.node, daily.node, examsEditor.node,
    errorSlot(), submit('Сохранить правила'));
  // Show the section containing the invalid field so the browser can focus it.
  form.addEventListener('invalid', event => {
    const details = event.target.closest('details');
    if (details) details.open = true;
  }, true);
  const modal = dialog('Правила семестра', form);
  modal.classList.add('wide');
  modal.addEventListener('close', () => modal.classList.remove('wide'), { once: true });
  submitForm(form, async () => {
    const weeklyGraph = Object.create(null);
    if (selectWorkload) savedWeekly.set(visibleLoad, weekly.read());
    const weeklyCells = selectWorkload ? [...savedWeekly.values()].flat() : weekly.read();
    for (const { workload, ...cell } of weeklyCells) {
      (weeklyGraph[workload] ||= []).push(cell);
    }
    const result = await api(`/drafts/${doc.id}/rules`, 'PATCH', {
      revision: doc.revision,
      rules: { weekly: weeklyGraph, in_person: inPerson.read(), remote: remote.read(),
        remote_workloads: [...new Set(remoteCodes.value.split(/\r?\n/).map(code => code.trim().toUpperCase()).filter(Boolean))],
        streams: streams.read(), daily: daily.read(),
        physical_education_subjects: sport.read(), assessments: examsEditor.read(),
        bells: bells.read(), default_shift: commonShift.value || null, no_group_windows: groupWindows.checked,
        no_teacher_windows: teacherWindows.checked, lecture_before_practice: lectureOrder.checked,
        days: rules.days || [], practices: rules.practices || [] },
    });
    modal.close();
    onSaved(result);
  });
}

export function practiceDialog(doc, onSaved) {
  const rules = doc.rules || {};
  const periods = rowsEditor('Периоды практики', 'В эти даты для выбранной группы или подгруппы обычные занятия недоступны.',
    rules.practices || [], data => {
      const group = select([['', 'Выберите группу'], ...names(doc.catalog.groups)], data.group || '',
        { required: true, 'aria-label': 'Группа практики' });
      const subgroup = select(subgroupOptions(doc, data.group), data.subgroup || '', { 'aria-label': 'Подгруппа практики' });
      group.addEventListener('change', () => {
        subgroup.replaceChildren(...subgroupOptions(doc, group.value)
          .map(([value, name]) => el('option', { value }, name)));
      });
      const type = select([['training', 'Учебная'], ['industrial', 'Производственная']], data.kind || 'training');
      const title = control('text', { required: true, maxlength: 255, value: data.title });
      const place = control('text', { maxlength: 255, value: data.place });
      const start = control('date', { required: true, value: data.starts_on });
      const end = control('date', { required: true, value: data.ends_on });
      const hours = control('number', { min: 0, max: 16, required: true, value: data.hours_per_day ?? 0 });
      return { view: el('div', { class: 'practice-fields' },
        el('div', { class: 'rule-fields' }, field('Группа', group), field('Подгруппа', subgroup), field('Вид практики', type)),
        el('div', { class: 'form-row' }, field('Название', title), field('Место', place)),
        el('div', { class: 'rule-fields' }, field('Начало', start), field('Окончание', end),
          field('Ак. часов в день', hours, '0 для периода без учёта часов'))),
      read: () => ({ group: group.value, subgroup: subgroup.value || null, kind: type.value,
        title: title.value.trim(), place: place.value.trim() || null, starts_on: start.value, ends_on: end.value,
        hours_per_day: Number(hours.value) }) };
    }, 'Добавить период практики');
  periods.node.open = true;
  const form = el('form', {}, periods.node, errorSlot(), submit('Сохранить практики'));
  const modal = dialog('Календарь практики', form);
  modal.classList.add('wide');
  modal.addEventListener('close', () => modal.classList.remove('wide'), { once: true });
  submitForm(form, async () => {
    const result = await api(`/drafts/${doc.id}/rules`, 'PATCH', {
      revision: doc.revision, rules: { ...rules, practices: periods.read() },
    });
    modal.close();
    onSaved(result);
  });
}

export function dayModeDialog(doc, group, day, onSaved) {
  const rules = doc.rules || {};
  const current = rules.days?.find(entry => entry.group === group && entry.day === day);
  const mode = select([['open', 'Обычный день'], ['closed', 'Закрыть для расчёта'], ['frozen', 'Заморозить занятия']],
    current?.mode || 'open');
  const description = el('p', { class: 'muted' });
  const text = {
    open: 'Генератор может ставить и переносить занятия в этот день.',
    closed: 'Генератор обходит этот день. Ручные правки доступны.',
    frozen: 'Генератор сохраняет все занятия дня и новых не добавляет. Ручные правки доступны.',
  };
  const describe = () => { description.textContent = text[mode.value]; };
  describe();
  mode.addEventListener('change', describe);
  const form = el('form', {}, field('Режим дня', mode), description, errorSlot(), submit('Сохранить режим дня'));
  const modal = dialog(`${doc.catalog.groups[group] || group} · ${dateLabel(day)}`, form);
  submitForm(form, async () => {
    const days = (rules.days || []).filter(entry => entry.group !== group || entry.day !== day);
    if (mode.value !== 'open') days.push({ group, day, mode: mode.value });
    const result = await api(`/drafts/${doc.id}/rules`, 'PATCH', { revision: doc.revision, rules: { ...rules, days } });
    modal.close();
    onSaved(result);
  });
}

export function weeklySummary(report) {
  if (!report?.workloads.length) return null;
  const format = number => number.toLocaleString('ru-RU', { maximumFractionDigits: 2 });
  function section(rows, byGroup) {
    return el('ul', { class: 'diagnostics' }, rows.slice(0, 100).map(row => el('li', {},
      [dateLabel(row.week), row.group, !byGroup && row.subject,
        `${format(row.scheduled)} / ${format(row.planned)} ак. ч.`].filter(Boolean).join(' · '))),
    rows.length > 100 && el('li', {}, `В отчёте ещё ${rows.length - 100} строк`));
  }
  return el('details', {}, el('summary', {}, 'Недельный график и размещённые часы'),
    el('p', {}, 'По группам с учётом доли подгруппы'),
    section(report.groups, true),
    el('details', {}, el('summary', {}, 'По строкам нагрузки'), section(report.workloads, false)));
}
