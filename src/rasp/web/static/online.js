import {
  api, btn, dateLabel, dialog, el, empty, errorSlot, field, heading, isoDate, link, names, offsetDays,
  notify, select, stamp, submit, submitForm,
} from './online-ui.js';
import { grid, resourceName } from './online-grid.js';
import { dayModeDialog, practiceDialog, rulesDialog, weeklySummary } from './online-rules.js';
import { excursionDialog, operationsQueue, retakeDialog } from './online-operations.js';

const screen = document.querySelector('#screen');
const navigation = document.querySelector('#navigation');
const staff = location.pathname === '/staff';
const helpLink = () => link('Помощь', '/help', 'text');
let user;
let desktop = false;
let draft;
let jobsTimer;
let revisionTimer;
const canEdit = () => user?.roles.some(role => role === 'editor' || role === 'leader');
const canPublish = () => user?.roles.includes('leader');
const canAdmin = () => user?.roles.includes('admin');

function setScreen(...nodes) {
  screen.removeAttribute('aria-busy');
  screen.replaceChildren(...nodes.filter(node => node != null && node !== false));
}

async function action(work) {
  try {
    await work();
  } catch (error) {
    notify(error.message, 'error');
  }
}

function updateQuery(key, value) {
  const url = new URL(location.href);
  if (value) url.searchParams.set(key, value);
  else url.searchParams.delete(key);
  history.replaceState(null, '', url);
}

function termName(row) {
  return `${row.year} · семестр ${row.semester}`;
}

async function publicSchedule() {
  const { publications } = await api('/public');
  if (!publications.length) {
    setScreen(heading('Расписание занятий'), empty('Расписание ещё не опубликовано',
      'Загляните сюда позже. Здесь появятся пары, аудитории и изменения.'));
    return;
  }
  const query = new URL(location.href).searchParams;
  const requested = query.get('publication');
  let publication = publications.find(row => String(row.id) === requested) || publications[0];
  let archived = false;
  if (requested && /^\d+$/.test(requested) && !publications.some(row => String(row.id) === requested)) {
    try {
      publication = await api(`/public/${requested}`);
      archived = true;
    } catch (error) {
      if (error.status !== 404) throw error;
    }
  }
  const doc = archived ? publication : await api(`/public/${publication.id}`);
  const choices = publications.map(p => [p.id, termName(p)]);
  if (archived) choices.push([doc.id, `${termName(doc)} · архив`]);
  const picker = select(choices, publication.id);
  picker.addEventListener('change', () => action(async () => {
    updateQuery('publication', picker.value);
    updateQuery('week', '');
    await publicSchedule();
  }));
  const description = `${archived ? 'Архив от' : 'Обновлено'} ${stamp(doc.published_at)}`;
  setScreen(heading('Расписание занятий', description,
    field('Учебный период', picker)), grid(doc, {
    exportUrl: `/api/online/public/${doc.id}/export.xlsx`, context: `${doc.title} · публикация №${doc.id}`,
  }));
}

function login({ setupToken, needsSetup } = {}) {
  if (needsSetup && !setupToken) {
    setScreen(heading('Первый запуск'), empty('Откройте программу через ярлык',
      'Ярлык откроет страницу, на которой можно создать администратора.'));
    return;
  }
  const username = el('input', { name: 'username', required: true, autocomplete: 'username', maxlength: 64 });
  const password = el('input', { name: 'password', required: true, type: 'password', maxlength: 256,
    autocomplete: needsSetup ? 'new-password' : 'current-password', minlength: needsSetup ? 12 : undefined });
  const form = el('form', { class: 'panel login-form' }, el('h1', {}, needsSetup ? 'Первый запуск' : 'Вход для сотрудников'),
    needsSetup && el('p', {}, 'Создайте администратора, чтобы загрузить учебные данные и составить расписание.'),
    field('Логин', username, needsSetup && '3–64 символа. Латиница, цифры, точка, дефис или подчёркивание.'),
    field('Пароль', password, needsSetup && 'Минимум 12 символов.'),
    errorSlot(), submit(needsSetup ? 'Создать администратора' : 'Войти'));
  setScreen(submitForm(form, async () => {
    const credentials = { username: username.value, password: password.value };
    if (needsSetup) {
      try {
        ({ user } = await api('/desktop-setup', 'POST', { ...credentials, token: setupToken }));
      } catch (error) {
        if (error.status !== 409) throw error;
        await start();
        return;
      }
      history.replaceState(null, '', location.pathname + location.search);
    } else {
      ({ user } = await api('/login', 'POST', credentials));
    }
    await dashboard();
  }));
}

function newDraft(terms) {
  if (!terms.length) return;
  const term = select(terms.map((row, index) => [index, termName(row)]), '0');
  const title = el('input', { maxlength: 120, required: true, value: 'Семестровое расписание' });
  const form = el('form', {}, field('Учебный период', term), field('Название черновика', title),
    errorSlot(), submit('Создать черновик'));
  const modal = dialog('Новый черновик', submitForm(form, async () => {
    const created = await api('/drafts', 'POST', { ...terms[Number(term.value)], title: title.value });
    modal.close();
    await loadDraft(created.id);
  }));
}

function importSemester() {
  const file = el('input', { type: 'file', accept: '.json,application/json', required: true });
  const preview = el('section', { class: 'transfer-preview', tabindex: '-1', hidden: true });
  const confirm = submit('Проверить пакет');
  const form = el('form', {}, field('Файл семестра', file, 'Выберите файл .rasp.json размером до 64 МиБ.'),
    preview, errorSlot(), confirm);
  const modal = dialog('Импорт семестра', form);
  let checked;
  file.addEventListener('change', () => {
    checked = undefined;
    preview.hidden = true;
    form.querySelector('[data-error]').hidden = true;
    confirm.textContent = 'Проверить пакет';
  });
  submitForm(form, async () => {
    const selected = file.files[0];
    if (selected.size > 64 * 1024 * 1024) throw new Error('Файл превышает 64 МиБ. Выберите пакет меньшего размера.');
    if (checked?.file === selected) {
      const saved = await api(`/semester-import/commit?digest=${checked.digest}`, 'POST', selected);
      modal.close();
      await loadDraft(saved.id);
      notify('Семестр открыт как черновик.', 'success');
      return;
    }
    const result = await api('/semester-import/preview', 'POST', selected);
    if (file.files[0] !== selected) return;
    checked = { file: selected, digest: result.digest };
    preview.replaceChildren(...[
      el('h3', {}, result.title),
      el('p', {}, termName(result)),
      el('dl', { class: 'transfer-summary' },
        el('div', {}, el('dt', {}, 'Размещено занятий'), el('dd', {}, `${result.placed_count} из ${result.lesson_count}`)),
        el('div', {}, el('dt', {}, 'Закреплено'), el('dd', {}, result.pinned_count)),
        el('div', {}, el('dt', {}, 'Отмены без отработки'), el('dd', {}, result.cancelled_count)),
        el('div', {}, el('dt', {}, 'Пересдачи'), el('dd', {}, result.retake_count)),
        el('div', {}, el('dt', {}, 'Периоды практики'), el('dd', {}, result.practice_count))),
      result.error_count > 0 && el('p', {}, `Ошибок для проверки перед публикацией: ${result.error_count}.`),
      result.issues.length > 0 && issueList(result.issues),
      el('p', { class: 'muted' }, result.current_publication_id
        ? 'Семестр откроется как черновик. Студенты продолжат видеть действующую публикацию.'
        : 'Семестр откроется как черновик. После проверки его сможет опубликовать руководитель.'),
    ].filter(Boolean));
    preview.hidden = false;
    confirm.textContent = 'Импортировать семестр';
    preview.focus();
  });
}

async function dashboard() {
  clearInterval(jobsTimer);
  clearInterval(revisionTimer);
  draft = null;
  navigation.replaceChildren(...[
    link('Для студентов', '/', 'text'),
    canEdit() && link('Черновики', '/staff', 'text'),
    canEdit() && link('Исходные данные', '/staff/data', 'text'),
    canAdmin() && btn('Пользователи', () => action(adminPanel), 'text'),
    helpLink(),
    desktop && canAdmin() && btn('Закрыть программу', () => action(async () => {
      await api('/desktop-stop', 'POST');
      clearInterval(jobsTimer);
      clearInterval(revisionTimer);
      navigation.replaceChildren();
      setScreen(heading('Программа закрывается', 'Текущий расчёт завершится. Эту вкладку можно закрыть.'));
    }), 'text'),
    btn('Выйти', () => action(async () => {
      await api('/logout', 'POST', {});
      clearInterval(jobsTimer);
      clearInterval(revisionTimer);
      user = null;
      navigation.replaceChildren(link('Расписание', '/', 'text'), helpLink());
      login();
    }), 'text'),
  ].filter(Boolean));
  if (!canEdit()) {
    await adminPanel();
    return;
  }
  const [{ drafts }, { terms }, { publications }] = await Promise.all([api('/drafts'), api('/terms'), api('/public')]);
  const list = rows => el('ul', { class: 'records' }, rows);
  const items = drafts.map(row => el('li', {},
    el('div', {}, el('strong', {}, row.title), el('small', {},
      `${termName(row)} · редакция ${row.revision}${row.generation_id ? ` · расчёт №${row.generation_id}` : ''}`)),
    btn('Открыть', () => action(() => loadDraft(row.id)), 'secondary',
      { 'aria-label': `Открыть черновик «${row.title}»` })));
  const releases = publications.map(row => el('li', {},
    el('div', {}, el('strong', {}, row.title), el('small', {}, `${termName(row)} · ${stamp(row.published_at)}`)),
    el('div', { class: 'actions' }, link('Открыть публикацию', `/?publication=${row.id}`),
      link('Экспортировать семестр', `/api/online/publications/${row.id}/semester-package`, 'text'),
      btn('Подготовить изменения', () => action(async () => {
        const created = await api(`/publications/${row.id}/amend`, 'POST', {});
        await loadDraft(created.id);
      })))));
  const queue = el('section', { class: 'panel', 'aria-label': 'Расчёты', hidden: true });
  const queryId = new URL(location.href).searchParams.get('draft');
  setScreen(heading('Рабочее расписание', null,
    [btn('Импортировать семестр', importSemester),
      terms.length ? btn('Создать черновик', () => newDraft(terms), 'primary') : link('Загрузить данные', '/staff/data', 'primary')]),
    el('div', { class: 'workbench' },
      el('div', {},
        el('section', { class: 'panel' }, el('h2', {}, 'Черновики'), items.length ? list(items) :
          el('p', {}, terms.length ? 'Создайте черновик, чтобы распределить пары на семестр.' :
            'Загрузите Excel с учебной нагрузкой и календарём, чтобы создать черновик.')),
        queue),
      el('section', { class: 'panel published-panel' }, el('h2', {}, 'Опубликованные семестры'),
        releases.length ? list(releases) : el('p', {}, 'Здесь появятся семестры, которые уже видят студенты.'))));
  attachJobs(queue);
  if (queryId && drafts.some(row => String(row.id) === queryId)) await loadDraft(queryId);
}

function attachJobs(queue) {
  clearInterval(jobsTimer);
  const statuses = { queued: 'В очереди', running: 'Идёт расчёт', succeeded: 'Готово', failed: 'Расчёт прерван' };
  const refresh = async () => {
    try {
      const { jobs } = await api('/jobs');
      if (!queue.isConnected) return;
      queue.hidden = !jobs.length;
      queue.replaceChildren(el('h2', {}, 'Расчёты'), el('ul', { class: 'records' }, jobs.slice(0, 8).map(job =>
        el('li', {}, el('div', {}, el('strong', {}, `Расчёт №${job.id}`),
          el('small', {}, [statuses[job.state], job.error].filter(Boolean).join(' · '))),
          job.result_id ? btn('Открыть вариант', () => action(() => loadDraft(job.result_id))) : null))));
    } catch (error) {
      if (queue.isConnected && error.status !== 401) {
        queue.hidden = false;
        queue.textContent = error.message;
      }
    }
  };
  void refresh();
  jobsTimer = setInterval(refresh, 4000);
}

async function loadDraft(id) {
  const previous = draft?.id;
  draft = await api(`/drafts/${id}`);
  updateQuery('draft', id);
  renderDraft();
  if (previous !== draft.id) {
    notify();
    window.scrollTo(0, 0);
    const title = screen.querySelector('h1');
    title.tabIndex = -1;
    title.focus({ preventScroll: true });
  }
}

function renderDraft() {
  const doc = draft;
  const pending = doc.lessons.filter(row => !row.date);
  const queue = el('section', { class: 'panel', hidden: true });
  const updated = el('div', { class: 'notice actions', role: 'status', hidden: true });
  const title = doc.base_publication_id ? 'Изменения к публикации' :
    doc.generation_id ? `Вариант расчёта №${doc.generation_id}` : 'Черновик';
  const back = btn('Все черновики', () => action(async () => { updateQuery('draft', ''); await dashboard(); }));
  const settings = doc.published_id ? [] : [
    btn('Практики', () => practiceDialog(doc, result => saveOperation(result, 'Периоды практики сохранены.'))),
    btn('Назначить пересдачу', () => retakeDialog(doc, null, saveOperation)),
    !doc.base_publication_id && btn('Правила семестра', () => rulesDialog(doc, result => {
      draft = result;
      renderDraft();
      notify('Правила семестра сохранены.', 'success');
    })),
    !doc.base_publication_id && btn('Импортировать правила из Excel', () => importRuleWorkbook(doc)),
  ];
  const actions = doc.published_id ? [link('Открыть публикацию', `/?publication=${doc.published_id}`, 'primary')] : [
    !doc.base_publication_id && btn('Рассчитать', event => action(async () => {
      event.target.disabled = true;
      try {
        await api(`/drafts/${doc.id}/generate`, 'POST', {
          revision: doc.revision, time_limit: doc.lessons.length > 5000 ? 300 : 30,
        });
        notify('Расчёт поставлен в очередь. Результат появится как отдельный черновик.', 'success');
        attachJobs(queue);
      } finally {
        event.target.disabled = false;
      }
    }), 'primary'),
    btn('Проверить расписание', () => action(() => review(doc)), !doc.base_publication_id ? 'secondary' : 'primary'),
  ];
  const status = doc.published_id ? `Опубликовано · №${doc.published_id}` : title;
  const onDayMode = doc.published_id || doc.base_publication_id ? null : (group, day) => {
    dayModeDialog(doc, group, day, result => {
      draft = result;
      renderDraft();
      notify('Режим дня сохранён.', 'success');
    });
  };
  function openLesson(row) {
    if (row.kind === 'retake') retakeDialog(doc, row, saveOperation);
    else if (row.cancelled) openCancelled(doc, row);
    else editLesson(doc, row);
  }
  setScreen(el('div', { class: 'draft-back actions' }, back,
    link('Экспортировать семестр', `/api/online/drafts/${doc.id}/semester-package`, 'text')),
    heading(doc.title, `${status} · ${termName(doc)} · редакция ${doc.revision}`, actions), updated,
    !doc.published_id && el('div', { class: 'draft-tools actions', role: 'group', 'aria-label': 'Настройки черновика' }, settings),
    grid(doc, { editable: !doc.published_id, onLesson: openLesson, onDayMode, staff: true }),
    !doc.published_id ? operationsQueue(doc, row => editLesson(doc, row, true)) : null,
    pending.length ? pendingLessons(doc, pending) : null,
    doc.generation_id ? generationSummary(doc) : null, queue);
  attachJobs(queue);
  clearInterval(revisionTimer);
  revisionTimer = setInterval(async () => {
    try {
      const { revision } = await api(`/drafts/${doc.id}/revision`);
      if (updated.isConnected && updated.hidden && revision !== doc.revision) {
        updated.replaceChildren(el('span', {}, 'Коллега обновил расписание.'),
          btn('Открыть актуальную редакцию', () => action(() => loadDraft(doc.id))));
        updated.hidden = false;
      }
    } catch (error) {
      if (updated.isConnected && error.status === 401) {
        clearInterval(revisionTimer);
        clearInterval(jobsTimer);
        notify('Сеанс завершён. Войдите снова.', 'error');
      }
    }
  }, 4000);
}

function generationSummary(doc) {
  let planned = 0;
  let scheduled = 0;
  for (const lesson of doc.lessons) {
    planned += lesson.hours;
    if (lesson.date && !lesson.cancelled) scheduled += lesson.hours;
  }
  return el('details', { class: 'panel', open: scheduled < planned },
    el('summary', {}, 'Диагностика расчёта'),
    el('p', {}, `Размещено ${scheduled} из ${planned} академических часов.`),
    doc.diagnostics?.length ? issueList(doc.diagnostics) : null);
}

function importRuleWorkbook(doc) {
  const input = el('input', { type: 'file', accept: '.xlsx', required: true });
  const checkButton = submit('Проверить книгу');
  const results = el('div', { role: 'status' });
  const form = el('form', {},
    field('Книга с правилами семестра', input, 'Правила заменяются только в разделах, которые есть в выбранной книге.'),
    errorSlot(), results, checkButton);
  const modal = dialog('Импорт правил семестра', form);
  const url = `/drafts/${doc.id}/rules-import`;
  input.addEventListener('change', () => results.replaceChildren());
  submitForm(form, async () => {
    results.replaceChildren();
    const file = input.files[0];
    try {
      const { digest, sheets } = await api(`${url}/preview?revision=${doc.revision}`, 'POST', file);
      if (file !== input.files[0]) return;
      const apply = btn('Применить правила', event => action(async () => {
        event.target.disabled = true;
        try {
          const updated = await api(`${url}/commit?revision=${doc.revision}&digest=${digest}`, 'POST', file);
          modal.close();
          saveOperation(updated, 'Правила из Excel сохранены.');
        } finally {
          event.target.disabled = false;
        }
      }), 'primary');
      const endings = { one: 'строка', few: 'строки', many: 'строк', other: 'строк' };
      const plural = new Intl.PluralRules('ru');
      results.append(el('p', {}, 'Книга прошла проверку. Будут обновлены разделы:'), el('ul', {},
        Object.entries(sheets).map(([name, count]) => el('li', {}, `${name} · ${count} ${endings[plural.select(count)]}`))), apply);
    } catch (error) {
      if (error.payload?.issues?.length) {
        results.append(el('ul', { class: 'diagnostics' }, error.payload.issues.slice(0, 60).map(issue =>
          el('li', {}, [issue.section, issue.row && `строка ${issue.row}`, issue.message].filter(Boolean).join(' · ')))));
      }
      throw error;
    }
  });
}

function saveOperation(result, message) {
  draft = result;
  renderDraft();
  notify(message, 'success');
}

function openCancelled(doc, row) {
  const reason = el('input', { maxlength: 500, required: true, value: 'Восстановление исходного занятия' });
  const form = el('form', {},
    el('p', { class: 'muted' }, `${row.group} · ${dateLabel(row.date)} · ${row.hours} ак. ч.`),
    row.excursion && el('p', {}, [row.excursion.title, row.excursion.place].filter(Boolean).join(' · ')),
    el('div', { class: 'actions' }, btn('Назначить отработку', () => editLesson(doc, row, true), 'primary'),
      btn(row.excursion ? 'Изменить экскурсию' : 'Добавить экскурсию', () => excursionDialog(doc, row, saveOperation))),
    field('Причина восстановления', reason), errorSlot(), submit('Вернуть без переноса'));
  const modal = dialog(`Отменено · ${row.subject_name}`, form);
  submitForm(form, async () => {
    const updated = await api(`/drafts/${doc.id}/lessons/${encodeURIComponent(row.id)}`, 'PATCH',
      { revision: doc.revision, reason: reason.value.trim(), changes: { cancelled: false } });
    modal.close();
    saveOperation(updated, 'Исходное занятие восстановлено.');
  });
}

function pendingLessons(doc, pending) {
  const groups = names(doc.catalog.groups);
  const filter = select([['', 'Все группы'], ...groups], '');
  const list = el('ul', { class: 'records pending-list' });
  const load = btn('Показать ещё', () => { limit += 40; draw(); });
  const workloads = new Map();
  for (const row of pending) {
    const entry = workloads.get(row.workload_code);
    if (entry) entry.remaining++;
    else workloads.set(row.workload_code, { row, remaining: 1 });
  }
  let limit = 40;
  function draw() {
    const rows = [...workloads.values()].filter(({ row }) => !filter.value || row.group === filter.value);
    list.replaceChildren(...rows.slice(0, limit).map(({ row, remaining }) => el('li', {},
      el('div', {}, el('strong', {}, resourceName(doc, row, 'subject')),
        el('small', {}, [row.group, resourceName(doc, row, 'teacher'),
          `${row.hours} ак. ч. за занятие`, `осталось ${remaining}`].join(' · '))),
      btn('Назначить', () => editLesson(doc, row), 'secondary', { 'data-pending': row.workload_code }))));
    load.hidden = rows.length <= limit;
  }
  filter.addEventListener('change', () => { limit = 40; draw(); });
  draw();
  return el('section', { class: 'panel' }, el('div', { class: 'panel-head' },
    el('h2', {}, `Неразмещённые занятия · ${pending.length}`), field('Группа', filter)), list, load);
}

function editLesson(doc, row, makeup = false) {
  const amended = Boolean(doc.base_publication_id);
  const chosenDate = new URL(location.href).searchParams.get('week');
  const day = el('input', { type: 'date', required: true,
    min: makeup ? row.date : undefined,
    value: makeup ? offsetDays(row.date, 1) : row.date || row.planned_week || chosenDate || doc.catalog.start || isoDate(new Date()) });
  const teacher = select(names(doc.catalog.teachers), row.teacher);
  const roomEntries = [['', 'Любая аудитория'], ...names(doc.catalog.rooms)];
  const firstRoom = row.two_rooms ? select(roomEntries, row.room || '') : null;
  const secondRoom = row.two_rooms ? select(roomEntries, row.room2 || '') : null;
  const choice = select([['', 'Выберите время и аудиторию']], '');
  const reason = el('textarea', { maxlength: 500, rows: 2, required: amended });
  if (makeup) reason.value = 'Отработка отменённого занятия';
  const pinned = el('input', { type: 'checkbox', checked: row.pinned });
  const ack = el('input', { type: 'checkbox' });
  const overloadText = el('p');
  const overload = el('section', { class: 'form-error', hidden: true },
    overloadText, el('label', { class: 'checkbox' }, ack, 'Подтверждаю превышение дневного лимита'));
  const includeRestricted = el('input', { type: 'checkbox' });
  const modeNotice = el('p', { class: 'muted' });
  const manualDay = el('div', { hidden: true }, modeNotice,
    el('label', { class: 'checkbox' }, includeRestricted, 'Показать варианты для ручного размещения'));
  const linked = el('ul', { class: 'diagnostics', hidden: true });
  const scope = select([['one', 'Только это занятие'], ['series', 'Серия в этом слоте через неделю']], 'one');
  const optionsButton = btn('Найти свободные варианты', () => void findOptions(), 'secondary');
  const form = el('form', {},
    el('p', { class: 'muted' }, `${row.group} · ${row.hours} ак. ч.${row.cancelled ? ' · отменено' : ''}`),
    row.stream && el('p', { class: 'muted' }, 'Правка общего занятия потока применяется ко всем его участникам.'),
    row.link_type === 'in_person' && el('p', { class: 'muted' }, 'Очная связка переносится одновременно для всех подгрупп.'),
    row.mode === 'remote' && el('p', { class: 'muted' }, 'Дистанционное занятие проходит без аудитории.'),
    makeup ? el('p', { class: 'muted' }, `Возвращает часы отменённого занятия за ${dateLabel(row.date)}.`) :
      row.planned_week && el('p', { class: 'muted' }, `Учебная неделя с ${dateLabel(row.planned_week)}`),
    row.committee?.length && el('p', { class: 'muted' },
      `Комиссия · ${row.committee.map(code => doc.catalog.teachers[code] || code).join(', ')}`),
    el('div', { class: 'form-row' }, field('Дата', day), field('Преподаватель', teacher)),
    manualDay,
    row.two_rooms && el('div', { class: 'form-row' }, field('Первая аудитория', firstRoom),
      field('Вторая аудитория', secondRoom)),
    el('div', { class: 'actions' }, optionsButton),
    field(row.mode === 'remote' ? 'Время' : row.two_rooms ? 'Время и две аудитории' : 'Время и аудитория', choice),
    linked, !makeup && !amended && row.date && field('Применить к', scope),
    !amended && el('label', { class: 'checkbox' }, pinned, 'Закрепить при пересчёте'),
    field(amended ? 'Причина изменения' : 'Примечание к правке', reason), overload,
    errorSlot(), el('div', { class: 'actions' },
      submit(makeup ? 'Сохранить отработку' : 'Сохранить занятие'),
      row.date && !row.cancelled && btn('Отменить занятие', () => save({ cancelled: true }), 'danger'),
      row.date && !row.cancelled && btn('Экскурсия вместо пары', () => excursionDialog(doc, row, saveOperation)),
      !amended && row.date && !row.cancelled && btn('Снять размещение', () => save({ date: null, pinned: false }), 'text')));
  const modal = dialog(makeup ? `Отработка · ${row.subject_name}` : resourceName(doc, row, 'subject'), form);
  let candidates = [];
  let request = 0;
  let saving = false;
  function showDayMode() {
    const marked = (doc.rules?.days || []).filter(entry => entry.day === day.value
      && (entry.group === row.group || row.link_type || row.stream));
    manualDay.hidden = !marked.length;
    modeNotice.textContent = marked.map(entry =>
      `${doc.catalog.groups[entry.group] || entry.group} · ${entry.mode === 'frozen' ? 'день заморожен' : 'день закрыт для расчёта'}`).join(' / ');
  }
  function showOverload(warnings = []) {
    overload.hidden = !warnings.length;
    overloadText.textContent = warnings.join(' · ');
    ack.checked = false;
    reason.required = amended;
  }
  ack.addEventListener('change', () => { reason.required = amended || ack.checked; });
  function describeSelection() {
    const option = choice.value === '' ? null : candidates[Number(choice.value)];
    showOverload(option?.warnings);
    linked.hidden = !option?.linked?.length;
    linked.replaceChildren(...(option?.linked || []).map(peer => el('li', {},
      [peer.group, peer.subgroup && `подгр. ${peer.subgroup}`, peer.subject_name,
        doc.catalog.teachers[peer.teacher], doc.catalog.rooms[peer.room]].filter(Boolean).join(' · '))));
  }
  choice.addEventListener('change', describeSelection);
  function includeCurrent() {
    const current = !makeup && row.date && row.slot && row.teacher === teacher.value && row.date === day.value
      && (!firstRoom?.value || firstRoom.value === row.room) && (!secondRoom?.value || secondRoom.value === row.room2);
    if (current) candidates.push({ date: row.date, slot: row.slot, teacher: row.teacher, room: row.room,
      ...(row.two_rooms ? { room2: row.room2 } : {}) });
    fillOptions();
  }
  function fillOptions() {
    choice.replaceChildren(el('option', { value: '' }, candidates.length ? 'Выберите время и аудиторию' : 'Нет свободных вариантов'),
      ...candidates.map((entry, index) => el('option', { value: String(index) },
        [doc.catalog.slots[entry.slot] || entry.slot, doc.catalog.rooms[entry.room] || entry.room,
          doc.catalog.rooms[entry.room2] || entry.room2, entry.warnings?.length && 'выше дневного лимита'].filter(Boolean).join(' · '))));
    const same = candidates.findIndex(entry => entry.slot === row.slot && entry.room === row.room
      && row.date === entry.date && (!row.two_rooms || row.room2 === entry.room2));
    if (same !== -1) choice.value = String(same);
    describeSelection();
  }
  async function findOptions() {
    if (!day.reportValidity()) return;
    const token = ++request;
    optionsButton.disabled = true;
    const error = form.querySelector('[data-error]');
    error.hidden = true;
    try {
      const query = new URLSearchParams({ date: day.value, teacher: teacher.value });
      if (makeup) query.set('makeup', 'true');
      if (!manualDay.hidden && includeRestricted.checked) query.set('include_restricted', 'true');
      if (firstRoom?.value) query.set('room', firstRoom.value);
      if (secondRoom?.value) query.set('room2', secondRoom.value);
      const { options } = await api(`/drafts/${doc.id}/options/${encodeURIComponent(row.id)}?${query}`);
      if (token !== request || !modal.open) return;
      candidates = options;
      fillOptions();
    } catch (problem) {
      if (token === request) {
        error.textContent = problem.message;
        error.hidden = false;
      }
    } finally {
      if (token === request) optionsButton.disabled = false;
    }
  }
  for (const input of [day, teacher, firstRoom, secondRoom].filter(Boolean)) input.addEventListener('change', () => {
    if (input === day) {
      includeRestricted.checked = false;
      showDayMode();
    }
    request++;
    candidates = [];
    includeCurrent();
    optionsButton.disabled = false;
    void findOptions();
  });
  includeRestricted.addEventListener('change', () => void findOptions());
  async function save(changes) {
    if (saving || !form.reportValidity()) return;
    saving = true;
    const error = form.querySelector('[data-error]');
    error.hidden = true;
    try {
      draft = await api(`/drafts/${doc.id}/lessons/${encodeURIComponent(row.id)}`, 'PATCH',
        { revision: doc.revision, changes, scope: makeup || amended || changes.cancelled ? 'one' : scope.value, makeup,
          reason: reason.value.trim() || null, allow_daily_overload: !overload.hidden && ack.checked });
      if (changes.date) updateQuery('week', changes.date);
      modal.close();
      renderDraft();
      const lesson = [...screen.querySelectorAll(`[data-lesson="${CSS.escape(row.id)}"]`)].find(node => node.getClientRects().length);
      const pending = screen.querySelector(`[data-pending="${CSS.escape(row.workload_code)}"]`);
      const focus = lesson || pending || screen.querySelector('h1');
      if (focus.tagName === 'H1') focus.tabIndex = -1;
      focus.focus();
      const notice = draft.advisories?.map(entry => entry.message).join(' · ');
      const message = makeup ? 'Отработка назначена.' : 'Правка сохранена.';
      notify(notice ? `${message} ${notice}` : message, notice ? 'warning' : 'success');
    } catch (problem) {
      error.textContent = problem.message;
      error.hidden = false;
      error.focus();
      const limits = problem.payload?.issues?.filter(entry => entry.code === 'group_day_limit') || [];
      if (limits.length) showOverload(limits.map(entry => entry.message));
      if (problem.status === 409) {
        form.append(btn('Открыть актуальную редакцию', () => action(async () => {
          await loadDraft(doc.id);
          modal.close();
        })));
      }
    } finally {
      saving = false;
    }
  }
  submitForm(form, async () => {
    if (choice.value === '') throw new Error('Выберите свободное время и аудиторию.');
    const { linked: peers, warnings, day_modes: dayModes, ...picked } = candidates[Number(choice.value)];
    await save({ ...picked, pinned: pinned.checked, cancelled: false });
  });
  showDayMode();
  includeCurrent();
  if (makeup || !row.date || row.link_type) void findOptions();
}

function issueList(issues) {
  return el('ul', { class: 'diagnostics' }, issues.slice(0, 60).map(issue =>
    el('li', { class: issue.severity }, issue.message)),
    issues.length > 60 && el('li', {}, `Ещё ${issues.length - 60} замечаний`));
}

async function review(doc) {
  const result = await api(`/drafts/${doc.id}/review`);
  if (result.revision !== doc.revision) {
    await loadDraft(doc.id);
    notify('Открыта актуальная редакция. Проверьте её перед публикацией.');
    return;
  }
  const replacement = result.replaces_publication_id;
  const canRelease = canPublish() && !result.issues.some(entry => entry.severity === 'error');
  const form = el('form', {},
    el('p', {}, `Размещено ${result.scheduled_hours} из ${result.planned_hours} академических часов.`),
    [result.makeup_hours && `Отработки · ${result.makeup_hours} ак. ч. уже входят в итог`,
      result.pending_makeup_hours && `К отработке · ${result.pending_makeup_hours} ак. ч.`,
      result.practice_hours && `Практика по календарю · ${result.practice_hours} ак. ч.`,
      result.retake_hours && `Пересдачи · ${result.retake_hours} ак. ч. отдельно`,
      doc.base_publication_id && result.practice_changes && 'Изменились периоды практики',
      doc.base_publication_id && result.retake_changes && 'Изменились пересдачи',
    ].filter(Boolean).map(message => el('p', { class: 'muted' }, message)),
    result.issues.length ? issueList(result.issues) : el('p', { class: 'validation-ok' }, 'Проверки пройдены.'),
    weeklySummary(result.weekly),
    result.changes.length ? el('ul', { class: 'diagnostics' }, result.changes.map(change => el('li', {},
      `${change.subject} · ${dateLabel(change.before.date)} → ${change.after.cancelled ? change.after.excursion?.title || 'отмена' :
        [dateLabel(change.after.date), doc.catalog.slots[change.after.slot], doc.catalog.teachers[change.after.teacher],
          doc.catalog.rooms[change.after.room], doc.catalog.rooms[change.after.room2]].filter(Boolean).join(' · ')}`))) : null,
    result.history.length ? el('details', {}, el('summary', {}, 'История действий'),
      el('ul', { class: 'diagnostics' }, result.history.map(change => el('li', {},
        `${stamp(change.created)} · ${change.actor} · редакция ${change.revision}`)))) : null,
    canRelease && replacement && el('label', { class: 'checkbox' },
      el('input', { type: 'checkbox', required: true }),
      `Заменить действующую публикацию №${replacement}. Предыдущая версия останется в архиве.`),
    errorSlot(),
    canRelease ? submit(replacement ? 'Опубликовать новую версию' : 'Опубликовать') :
      !canPublish() ? el('p', { class: 'muted' }, 'Опубликовать расписание может руководитель.') : null);
  const modal = dialog('Проверка расписания', form);
  if (form.querySelector('[type=submit]')) submitForm(form, async () => {
    await api(`/drafts/${doc.id}/publish`, 'POST', { revision: doc.revision, replace_publication_id: replacement });
    modal.close();
    updateQuery('draft', '');
    await dashboard();
    notify('Расписание опубликовано.', 'success');
  });
}

const roles = { editor: 'Ответственный', leader: 'Руководитель', admin: 'Администратор' };

async function adminPanel() {
  clearInterval(jobsTimer);
  clearInterval(revisionTimer);
  const { users } = await api('/users');
  setScreen(heading('Пользователи', 'Учётные записи сотрудников и права доступа.',
    btn('Добавить сотрудника', () => userDialog(), 'primary')),
    el('ul', { class: 'records panel' }, users.map(account => el('li', {},
      el('div', {}, el('strong', {}, account.username),
        el('small', {}, [account.roles.map(role => roles[role]).join(', '), account.enabled ? '' : 'Доступ отключён'].filter(Boolean).join(' · '))),
      btn('Настроить', () => userDialog(account))))));
}

function userDialog(account) {
  const username = el('input', { required: true, autocomplete: 'off', value: account?.username, readonly: Boolean(account), maxlength: 64 });
  const password = el('input', { required: !account, type: 'password', autocomplete: 'new-password', minlength: 12, maxlength: 256 });
  const inputs = Object.entries(roles).map(([role, caption]) =>
    [role, caption, el('input', { type: 'checkbox', checked: account?.roles.includes(role) })]);
  const enabled = el('input', { type: 'checkbox', checked: account?.enabled });
  const form = el('form', {}, field('Логин', username), field(account ? 'Новый пароль' : 'Пароль', password),
    el('fieldset', {}, el('legend', {}, 'Полномочия'), inputs.map(([, caption, box]) => el('label', { class: 'checkbox' }, box, caption))),
    account && el('label', { class: 'checkbox' }, enabled, 'Доступ включён'),
    errorSlot(), submit('Сохранить'));
  const modal = dialog(account ? 'Настроить сотрудника' : 'Добавить сотрудника', form);
  submitForm(form, async () => {
    const selected = inputs.filter(([, , box]) => box.checked).map(([role]) => role);
    if (!selected.length) throw new Error('Выберите хотя бы одну роль.');
    const payload = { roles: selected };
    if (password.value) payload.password = password.value;
    if (account) {
      await api(`/users/${encodeURIComponent(account.username)}`, 'PATCH', { ...payload, enabled: enabled.checked });
    } else {
      await api('/users', 'POST', { ...payload, username: username.value.trim() });
    }
    modal.close();
    ({ user } = await api('/session'));
    if (canAdmin()) await adminPanel();
    else if (user) await dashboard();
    else login();
    notify('Учётная запись сохранена.', 'success');
  });
}

async function start() {
  try {
    if (!staff) {
      await publicSchedule();
      return;
    }
    navigation.replaceChildren(link('Расписание', '/', 'text'), helpLink());
    const session = await api('/session');
    ({ user } = session);
    desktop = Boolean(session.desktop);
    const setupToken = new URLSearchParams(location.hash.slice(1)).get('desktop-setup');
    if (setupToken && !session.desktop_setup_needed) {
      history.replaceState(null, '', location.pathname + location.search);
    }
    if (user) await dashboard();
    else login({ setupToken, needsSetup: session.desktop_setup_needed });
  } catch (error) {
    setScreen(heading(staff ? 'Рабочее расписание' : 'Расписание занятий'),
      empty('Не удалось открыть расписание', error.message, btn('Загрузить снова', start, 'primary')));
  }
}

void start();
