'use strict';

(() => {
  const byId = (id) => document.getElementById(id);
  const menu = document.querySelector('.menu-toggle');
  if (menu) {
    const nav = byId('main-nav');
    const isOpen = () => menu.getAttribute('aria-expanded') === 'true';
    const close = () => menu.setAttribute('aria-expanded', 'false');
    menu.addEventListener('click', () => menu.setAttribute('aria-expanded', String(!isOpen())));
    document.addEventListener('click', (event) => {
      if (!menu.contains(event.target)) close();
    });
    document.addEventListener('focusin', (event) => {
      if (!menu.contains(event.target) && !nav.contains(event.target)) close();
    });
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && isOpen()) {
        close();
        menu.focus();
      }
    });
    menu.hidden = false;
  }

  const back = byId('global-back-button');
  if (back && document.referrer && new URL(document.referrer).origin === location.origin) {
    back.addEventListener('click', (event) => {
      if (history.length <= 1 || event.ctrlKey || event.metaKey || event.shiftKey) return;
      event.preventDefault();
      history.back();
    });
  }

  const search = byId('lane-search');
  if (search) {
    const lanes = [...document.querySelectorAll('[data-lane]')];
    const filter = () => {
      const term = search.value.toLowerCase().trim();
      let count = 0;
      for (const lane of lanes) {
        lane.hidden = !lane.dataset.lane.toLowerCase().includes(term);
        if (!lane.hidden) count++;
      }
      byId('lane-count').textContent = term ? count + ' из ' + lanes.length : count;
      byId('lane-no-match').hidden = count > 0;
    };
    search.hidden = false;
    search.addEventListener('input', filter);
    window.addEventListener('pageshow', filter);
    byId('lane-clear').addEventListener('click', () => {
      search.value = '';
      filter();
      search.focus();
    });
  }

  document.querySelectorAll('tr[data-href]').forEach((row) => {
    row.addEventListener('click', (event) => {
      if (event.target.closest('a,button,input,select,textarea,details,summary')) return;
      if (!window.getSelection()?.isCollapsed) return;
      location.assign(row.dataset.href);
    });
    row.addEventListener('keydown', (event) => {
      if (event.target === row && (event.key === 'Enter' || event.key === ' ')) {
        event.preventDefault();
        location.assign(row.dataset.href);
      }
    });
  });

  const range = byId('range-select');
  const statistics = document.querySelector('.statistics-filters');
  if (statistics && matchMedia('(max-width: 900px)').matches) statistics.open = false;
  document.querySelectorAll('.manual-period').forEach((input) => {
    input.addEventListener('input', () => { if (range) range.value = 'custom'; });
  });

  // Меню закрываются друг за другом, сохраняя все выбранные значения.
  const filters = document.querySelectorAll('.multi-filter');
  filters.forEach((filter) => {
    const summary = filter.querySelector('summary');
    filter.addEventListener('change', () => {
      const count = filter.querySelectorAll('input:checked').length;
      summary.textContent = count ? 'Выбрано: ' + count : 'Все значения';
    });
    filter.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') {
        filter.open = false;
        summary.focus();
      }
    });
    filter.addEventListener('focusout', (event) => {
      if (event.relatedTarget && !filter.contains(event.relatedTarget)) filter.open = false;
    });
  });
  document.addEventListener('click', (event) => {
    for (const filter of filters) {
      if (filter.open && !filter.contains(event.target)) filter.open = false;
    }
  });

  document.querySelectorAll('[data-toggle-group]').forEach((button) => {
    const boxes = [...button.form.querySelectorAll('.' + button.dataset.toggleGroup)];
    const allSelected = () => boxes.every((box) => box.checked);
    const update = () => {
      button.textContent = allSelected() ? 'Снять выбор' : 'Выбрать все';
    };
    button.disabled = !boxes.length;
    button.addEventListener('click', () => {
      const checked = !allSelected();
      boxes.forEach((box) => { box.checked = checked; });
      update();
    });
    boxes.forEach((box) => box.addEventListener('change', update));
    update();
  });

  const top = byId('scroll-top-button');
  if (top) {
    const refresh = () => { top.hidden = window.scrollY < 500; };
    window.addEventListener('scroll', refresh, {passive: true});
    top.addEventListener('click', () => window.scrollTo({top: 0}));
    refresh();
  }

  // Действия перезапуска доступны только после подключения подтверждения.
  const overlay = byId('operation-overlay');
  document.querySelectorAll('form[data-confirm]').forEach((form) => {
    form.addEventListener('submit', (event) => {
      if (!window.confirm(form.dataset.confirm)) event.preventDefault();
    });
    const restart = form.querySelector('[data-restart]');
    if (restart) restart.disabled = false;
  });
  if (overlay) {
    document.addEventListener('submit', (event) => {
      const form = event.target;
      if (event.defaultPrevented || form.hasAttribute('data-no-progress')) return;
      if (!overlay.classList.contains('hidden')) {
        event.preventDefault();
        return;
      }
      byId('operation-overlay-title').textContent = event.submitter?.textContent.trim() || 'Обработка запроса';
      byId('operation-overlay-message').textContent = form.dataset.progressMessage || 'Ожидание ответа сервера…';
      overlay.classList.remove('hidden');
    });
    window.addEventListener('pageshow', () => overlay.classList.add('hidden'));
  }

  // Следующий опрос начинается после ответа. При потере связи увеличиваем интервал.
  const panel = byId('global-progress-panel');
  if (!panel) return;
  const detail = document.querySelector('[data-operation-status]');
  const watching = detail && ['queued', 'running'].includes(detail.dataset.operationStatus);
  const api = watching ? detail.dataset.api : panel.dataset.api;
  const warning = byId('operation-warning');
  const percent = (value) => Math.min(100, Math.max(0, Number(value) || 0));

  function renderActive(item) {
    panel.classList.toggle('hidden', !item);
    if (!item) return;
    byId('global-progress-title').textContent = item.title || 'Выполняется операция';
    byId('global-progress-message').textContent = item.message || item.stage || '';
    byId('global-progress-bar').style.width = percent(item.percent) + '%';
    byId('global-progress-percent').textContent = percent(item.percent).toFixed(1) + '%';
  }

  function renderDetail(item) {
    warning.hidden = true;
    byId('operation-message').textContent = item.message || '';
    byId('operation-stage').textContent = item.stage || '';
    byId('operation-percent').textContent = percent(item.percent).toFixed(1) + '%';
    byId('operation-counter').textContent = (item.current || 0) + ' / ' + (item.total || 0);
    byId('operation-progress-bar').style.width = percent(item.percent) + '%';
    byId('operation-status').textContent = item.status === 'running' ? 'Выполняется' : 'В очереди';
  }

  let errors = 0;
  async function poll() {
    if (document.hidden) {
      setTimeout(poll, 3000);
      return;
    }
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch(api, {
        headers: {Accept: 'application/json'}, cache: 'no-store', signal: controller.signal,
      });
      if ([401, 403].includes(response.status) || response.redirected) {
        renderActive(null);
        byId('session-notice').hidden = false;
        return;
      }
      if (!response.ok) throw new Error('HTTP ' + response.status);
      const data = await response.json();
      errors = 0;
      if (!watching) {
        renderActive(data.operations?.[0]);
      } else if (['completed', 'failed'].includes(data.status)) {
        // Сервер отрисует и неуспешный результат, включая код и потоки вывода.
        if (data.status === 'completed' && data.result_url &&
            new URL(data.result_url, location.href).origin === location.origin) {
          location.replace(data.result_url);
        } else {
          location.reload();
        }
        return;
      } else {
        renderDetail(data);
      }
    } catch {
      errors++;
      renderActive(null);
      if (watching) warning.hidden = false;
    } finally {
      clearTimeout(timeout);
    }
    const interval = watching ? 1500 : 5000;
    setTimeout(poll, Math.min(30000, interval * 2 ** errors));
  }
  poll();
})();
