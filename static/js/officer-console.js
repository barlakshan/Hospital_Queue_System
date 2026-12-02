/* =====================================================
   Hospital queue — Staff Console JS
   Real-time queue management with WebSocket + AJAX
   ===================================================== */

/* Forms that need a confirmation prompt declare it in data-confirm; the page
   policy forbids inline onsubmit/onclick handlers. */
document.addEventListener('submit', event => {
  const question = event.target.dataset.confirm;
  if (question && !window.confirm(question)) event.preventDefault();
});

const OfficerConsole = (() => {
  let socket = null;
  let currentCounterId = null;
  let currentTokenId = null;
  let servingData = null;
  let waitingTokens = [];
  // The patient each open dialog is about; the queue re-renders underneath.
  let priorityTarget = null;
  let transferTarget = null;

  /* Escape untrusted text (customer names are public input) before it is
     interpolated into innerHTML templates. */
  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
  }

  /* ── Bootstrap ── */
  function init(counterId, branchId, currentToken) {
    currentCounterId = counterId;
    connectSocket(branchId);
    bindButtons();
    // Resume the patient already called by this staff member (page reload,
    // second tab) so they can complete it before calling the next one.
    if (currentToken) renderServing(currentToken);
    loadWaitingQueue();
    startHeartbeat();
  }

  /* ── Socket.IO ── */
  function connectSocket(branchId) {
    if (typeof io !== 'function') {
      setStatus('disconnected');
      return;
    }

    socket = io({ transports: ['websocket', 'polling'] });

    socket.on('connect', () => {
      socket.emit('join_branch', { branch_id: branchId });
      setStatus('connected');
    });

    socket.on('disconnect', () => setStatus('disconnected'));

    socket.on('queue_update', (data) => {
      updateWaitingCount(data.waiting_count);
      refreshQueue();
    });

    // Sent only to this staff member's own room: a call made from another
    // tab or device of the same account.
    socket.on('token_called', (data) => {
      if (data && data.token_id !== currentTokenId) renderServing(data);
    });
  }

  /* ── Call next ── */
  function callNext() {
    const btn = document.getElementById('btn-call-next');
    btn.disabled = true;
    btn.textContent = 'Calling…';

    fetch('/api/queue/call-next', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ counter_id: currentCounterId }),
    })
    .then(async r => {
      if (r.status === 204) {
        showToast('No patients waiting', 'info');
        return null;
      }
      const data = await r.json();
      if (!r.ok) throw new Error(data.error || 'Unable to call the next patient');
      return data;
    })
    .then(data => {
      if (data) renderServing(data);
    })
    .catch(error => showToast(error.message || 'Network error — try again', 'error'))
    .finally(() => {
      btn.disabled = false;
      btn.innerHTML = '<i class="ti ti-phone-call"></i> Call next';
    });
  }

  /* ── Start consultation ── */
  function startService(tokenId) {
    fetch(`/api/queue/token/${Number(tokenId)}/start`, { method: 'POST' })
    .then(async r => {
      const data = await r.json();
      if (!r.ok) throw new Error(data.error || 'Unable to start consultation');
      showToast('Consultation started', 'success');
      const startBtn = document.getElementById('btn-start-service');
      if (startBtn) startBtn.remove();
    })
    .catch(error => showToast(error.message || 'Network error — try again', 'error'));
  }

  /* ── Complete service ── */
  function completeService(tokenId) {
    const summaryInput = document.getElementById(`condition-summary-${tokenId}`);
    const conditionSummary = summaryInput ? summaryInput.value.trim() : '';
    const referTo = document.getElementById(`complete-refer-${Number(tokenId)}`);
    if (referTo && referTo.value) {
      completeAndRefer(tokenId, Number(referTo.value), conditionSummary);
      return;
    }
    fetch(`/api/queue/token/${Number(tokenId)}/complete`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ condition_summary: conditionSummary }),
    })
    .then(async r => {
      const data = await r.json();
      if (!r.ok) throw new Error(data.error || 'Unable to complete service');
      showToast('Service completed', 'success');
      clearServing();
      refreshQueue();
    })
    .catch(error => showToast(error.message || 'Network error — try again', 'error'));
  }

  /* Completing the visit and referring the patient is one step: referring
     closes the current ticket and issues the new one. */
  function completeAndRefer(tokenId, serviceTypeId, note) {
    fetch(`/api/queue/token/${Number(tokenId)}/transfer`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ service_type_id: serviceTypeId, note }),
    })
    .then(async r => {
      const data = await r.json();
      if (!r.ok) throw new Error(data.error || 'Unable to refer the patient');
      showToast(`${data.token} completed and referred to ${data.service}. New number ${data.new_token} sent to the patient.`,
                'success', 8000);
      clearServing();
      refreshQueue();
    })
    .catch(error => showToast(error.message || 'Network error — try again', 'error', 6000));
  }

  /* Destinations for the "then refer to" choice, shared with the referral dialog. */
  function referOptions(currentServiceId) {
    const source = document.getElementById('transfer-service');
    if (!source) return '';
    return Array.from(source.options)
      .filter(o => o.value && Number(o.value) !== Number(currentServiceId))
      .map(o => `<option value="${esc(o.value)}">${esc(o.textContent)}</option>`)
      .join('');
  }

  /* ── Mark no-show ── */
  function markNoShow(tokenId) {
    fetch(`/api/queue/token/${Number(tokenId)}/no-show`, { method: 'POST' })
    .then(async r => {
      const data = await r.json();
      if (!r.ok) throw new Error(data.error || 'Unable to mark no-show');
      showToast('Marked as no-show', 'warning');
      clearServing();
      refreshQueue();
    })
    .catch(error => showToast(error.message || 'Network error — try again', 'error'));
  }

  /* ── Priority: confirm a patient's request, or decline it (NONE) ── */
  function setPriority(tokenId, reason) {
    fetch(`/api/queue/token/${Number(tokenId)}/priority`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ priority_reason: reason }),
    })
    .then(async r => {
      const data = await r.json();
      if (!r.ok) throw new Error(data.error || 'Unable to change priority');
      showToast(data.message || 'Priority updated', 'success');
      refreshQueue();
    })
    .catch(error => showToast(error.message || 'Network error — try again', 'error'));
  }

  /* ── Priority chosen by staff for a selected patient ── */
  function openPriorityDialog(token) {
    const dialog = document.getElementById('priority-dialog');
    if (!dialog || !token) return;
    priorityTarget = token.id;
    document.getElementById('priority-patient').textContent =
      `${token.token_number} · ${token.customer_name}`;
    document.getElementById('priority-reason').value =
      token.is_priority ? String(token.priority_reason).toUpperCase() : 'NONE';
    dialog.showModal();
  }

  function submitPriority(event) {
    event.preventDefault();
    setPriority(priorityTarget, document.getElementById('priority-reason').value);
    document.getElementById('priority-dialog').close();
  }

  /* ── Refer to another service ── */
  function openTransferDialog(token, note = '') {
    const dialog = document.getElementById('transfer-dialog');
    if (!dialog || !token) return;
    transferTarget = token.id;
    document.getElementById('transfer-patient').textContent =
      `${token.token_number} · ${token.customer_name} · ${token.service}`;
    const select = document.getElementById('transfer-service');
    select.value = '';
    // The queue the patient is already in is not a destination.
    Array.from(select.options).forEach(option => {
      option.hidden = option.disabled = Number(option.value) === Number(token.service_type_id);
    });
    document.getElementById('transfer-priority').value = '';
    document.getElementById('transfer-note').value = note;
    dialog.showModal();
  }

  function submitTransfer(event) {
    event.preventDefault();
    const tokenId = Number(transferTarget);
    const button = document.getElementById('transfer-submit');
    button.disabled = true;
    fetch(`/api/queue/token/${tokenId}/transfer`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        service_type_id: Number(document.getElementById('transfer-service').value),
        priority_reason: document.getElementById('transfer-priority').value || null,
        note: document.getElementById('transfer-note').value.trim(),
      }),
    })
    .then(async r => {
      const data = await r.json();
      if (!r.ok) throw new Error(data.error || 'Unable to refer the patient');
      document.getElementById('transfer-dialog').close();
      showToast(`${data.token} referred to ${data.service}. New number ${data.new_token} sent to the patient.`,
                'success', 8000);
      if (tokenId === currentTokenId) clearServing();
      refreshQueue();
    })
    .catch(error => {
      // The dialog covers the toast, so close it before reporting.
      document.getElementById('transfer-dialog').close();
      showToast(error.message || 'Network error — try again', 'error', 6000);
      refreshQueue();
    })
    .finally(() => { button.disabled = false; });
  }

  /* ── Load waiting queue ── */
  function loadWaitingQueue() {
    fetch('/api/queue/waiting')
    .then(async response => {
      if (!response.ok) throw new Error('Unable to load the waiting queue');
      const tokens = await response.json();
      if (!Array.isArray(tokens)) throw new Error('Invalid waiting queue response');
      renderQueue(tokens);
    })
    .catch(error => {
      const el = document.getElementById('queue-list');
      if (el) {
        el.innerHTML = '';
        const message = document.createElement('div');
        message.className = 'text-center py-4 text-muted';
        message.textContent = 'Waiting queue could not be loaded. Please retry.';
        const retry = document.createElement('button');
        retry.type = 'button';
        retry.className = 'btn-pb-outline mt-2';
        retry.textContent = 'Retry';
        retry.addEventListener('click', loadWaitingQueue);
        el.append(message, retry);
      }
      console.error('Failed to load waiting queue:', error);
    });
  }

  function refreshQueue() {
    setTimeout(loadWaitingQueue, 300);
  }

  /* ── Render helpers ── */
  function referralMarkup(referral) {
    if (!referral) return '';
    return `
      <div class="mb-3" style="font-size:12px;">
        <strong>Referred from ${esc(referral.service)}</strong> (${esc(referral.token_number)})
        ${referral.note ? `<div style="white-space:pre-wrap;">${esc(referral.note)}</div>` : ''}
      </div>`;
  }

  function historyMarkup(history) {
    if (!history) return '';
    const visits = history.visits || [];
    const items = visits.map(v => `
      <div style="padding:6px 0;border-top:0.5px solid #e5e5e5;">
        <div style="font-size:11px;color:#888;">${esc(v.date)} · ${esc(v.service)} · ${esc(v.location)}</div>
        ${v.other_name ? `<div style="font-size:11px;color:var(--pb-red);">Recorded under a different name: ${esc(v.name)}</div>` : ''}
        <div style="font-size:12px;white-space:pre-wrap;">${v.note ? esc(v.note) : '<span style="color:#aaa;">No note recorded</span>'}</div>
      </div>`).join('');
    return `
      <div id="patient-history" class="mb-3">
        <div class="pb-form-label">Patient history</div>
        ${history.summary ? `<div style="font-size:12px;margin-bottom:6px;white-space:pre-wrap;"><strong>Patient summary:</strong> ${esc(history.summary)}</div>` : ''}
        ${visits.length
          ? `<div style="font-size:11px;color:#888;">Showing ${visits.length} of ${Number(history.total)} earlier visits</div>
             <div style="max-height:220px;overflow-y:auto;">${items}</div>`
          : '<div style="font-size:12px;color:#aaa;">No earlier visits recorded</div>'}
      </div>`;
  }

  function renderServing(data) {
    const el = document.getElementById('serving-section');
    if (!el) return;
    currentTokenId = Number(data.token_id);
    servingData = data;
    const startButton = data.status === 'called'
      ? `<button id="btn-start-service" class="btn-pb-primary w-100 mb-2" data-action="start" data-token="${Number(data.token_id)}">
           <i class="ti ti-player-play"></i> Start consultation
         </button>`
      : '';
    el.innerHTML = `
      <div class="pb-ticket mb-3">
        <div class="pb-ticket-service">${esc(data.service)}</div>
        <div class="pb-ticket-number">${esc(data.token_number)}</div>
        <div class="pb-ticket-meta">
          <div class="pb-ticket-meta-box">
            <div class="pb-ticket-meta-val">${esc(String(data.customer_name || '').split(' ')[0])}</div>
            <div class="pb-ticket-meta-lbl">Customer</div>
          </div>
          <div class="pb-ticket-meta-box">
            <div class="pb-ticket-meta-val">${esc(data.counter || '—')}</div>
            <div class="pb-ticket-meta-lbl">Counter</div>
          </div>
          ${data.is_priority ? `<div class="pb-ticket-meta-box" style="background:rgba(255,203,71,.25);">
            <div class="pb-ticket-meta-val" style="font-size:12px;">★ ${esc(data.priority_reason)}</div>
            <div class="pb-ticket-meta-lbl">Priority</div>
          </div>` : ''}
        </div>
      </div>
      ${referralMarkup(data.referred_from)}
      ${historyMarkup(data.history)}
      <div class="mb-3">
        <label for="condition-summary-${Number(data.token_id)}" class="pb-form-label">
          Brief condition summary (optional)
        </label>
        <textarea id="condition-summary-${Number(data.token_id)}"
                  class="pb-form-control" rows="3" maxlength="500"
                  placeholder="Record the patient's condition, if needed"></textarea>
      </div>
      ${startButton}
      <div class="mb-2">
        <label for="complete-refer-${Number(data.token_id)}" class="pb-form-label">
          Then refer to another department (optional)
        </label>
        <select id="complete-refer-${Number(data.token_id)}" class="pb-form-control">
          <option value="">No referral — just complete</option>
          ${referOptions(data.service_type_id)}
        </select>
      </div>
      <button id="btn-complete" class="btn-pb-success w-100 mb-2" data-action="complete" data-token="${Number(data.token_id)}">
        <i class="ti ti-check"></i> Mark complete
      </button>
      <button class="btn-pb-outline w-100 mb-2" data-action="transfer-serving" data-token="${Number(data.token_id)}">
        <i class="ti ti-arrow-forward-up"></i> Refer to another service
      </button>
      <button class="btn-pb-outline w-100" data-action="no-show" data-token="${Number(data.token_id)}">
        <i class="ti ti-user-off"></i> No-show
      </button>
    `;
    // Voice announcement if priority
    if (data.is_priority && 'speechSynthesis' in window) {
      const msg = new SpeechSynthesisUtterance(
        `Token ${String(data.token_number).split('').join(' ')}, please proceed to ${data.counter || 'the counter'}. Priority patient.`
      );
      msg.lang = 'en-US';
      window.speechSynthesis.speak(msg);
    }
  }

  function clearServing() {
    currentTokenId = null;
    const el = document.getElementById('serving-section');
    if (el) el.innerHTML = `
      <div class="text-center py-4 text-muted">
        <i class="ti ti-armchair-2" style="font-size:32px;opacity:.3;display:block;margin-bottom:8px;"></i>
        No patient being seen<br>
        <small>Press "Call next" to serve the next patient</small>
      </div>`;
  }

  function renderQueue(tokens) {
    const el = document.getElementById('queue-list');
    if (!el) return;
    waitingTokens = tokens;
    updateWaitingCount(tokens.length);

    if (!tokens.length) {
      el.innerHTML = `<div class="text-center py-4 text-muted">
        <i class="ti ti-mood-happy" style="font-size:28px;opacity:.3;display:block;margin-bottom:6px;"></i>
        Queue is empty
      </div>`;
      return;
    }

    el.innerHTML = tokens.map(t => `
      <div class="pb-queue-item ${t.is_priority ? 'priority just-added' : ''}" data-id="${Number(t.id)}" style="flex-wrap:wrap;">
        <div class="pb-queue-token">${esc(t.token_number)}</div>
        <div class="pb-queue-info">
          <div class="pb-queue-name">${esc(t.customer_name)}</div>
          <div class="pb-queue-svc">${esc(t.service)}${t.referred_from ? ` · referred from ${esc(t.referred_from.service)}` : ''}</div>
        </div>
        ${t.is_priority
          ? `<span class="pb-priority-badge">★ ${esc(t.priority_reason)}</span>`
          : t.priority_requested
            ? `<span class="pb-priority-badge" style="opacity:.7;" title="Requested by patient">? ${esc(t.priority_requested)}</span>
               <button class="btn-pb-outline" style="padding:1px 6px;font-size:11px;" data-action="priority" data-token="${Number(t.id)}" data-reason="${esc(String(t.priority_requested).toUpperCase())}">Confirm</button>
               <button class="btn-pb-outline" style="padding:1px 6px;font-size:11px;" data-action="priority" data-token="${Number(t.id)}" data-reason="NONE">Decline</button>`
            : `<span style="font-size:11px;color:#aaa;">~${Number(t.estimated_wait) || 0}m</span>`
        }
        <div style="flex-basis:100%;display:flex;justify-content:flex-end;gap:6px;">
          <button class="btn-pb-outline" style="padding:1px 8px;font-size:11px;" data-action="choose-priority" data-token="${Number(t.id)}">★ Priority</button>
          <button class="btn-pb-outline" style="padding:1px 8px;font-size:11px;" data-action="transfer-waiting" data-token="${Number(t.id)}">Refer</button>
        </div>
      </div>
    `).join('');

    // Remove flash class after animation
    setTimeout(() => {
      document.querySelectorAll('.just-added').forEach(el => el.classList.remove('just-added'));
    }, 700);
  }

  function updateWaitingCount(count) {
    const el = document.getElementById('waiting-count');
    if (el) el.textContent = count;
    const badge = document.getElementById('sidebar-waiting-count');
    if (badge) badge.textContent = count;
    const queueCount = document.getElementById('queue-count');
    if (queueCount) queueCount.textContent = count;
  }

  /* ── UI helpers ── */
  function setStatus(status) {
    const map = {
      connected:    { text: 'Online',        cls: 'green' },
      disconnected: { text: 'Reconnecting…', cls: 'red'  },
    };
    const s = map[status];
    const markup = `<span class="pb-online-dot" style="background:${s.cls === 'red' ? 'var(--pb-red)' : 'var(--pb-green)'}"></span> ${s.text}`;
    ['navbar-connection-status', 'connection-status'].forEach(id => {
      const el = document.getElementById(id);
      if (el) el.innerHTML = markup;
    });
  }

  function showToast(message, type = 'info', duration = 3000) {
    const colours = {
      success: 'var(--pb-green-light)',
      error:   'var(--pb-red-light)',
      warning: 'var(--pb-yellow-light)',
      info:    'var(--pb-dark-light)',
    };
    const toast = document.createElement('div');
    toast.style.cssText = `
      position:fixed;bottom:20px;right:20px;z-index:9999;
      background:${colours[type]};border-radius:8px;
      padding:12px 16px;font-size:13px;
      box-shadow:0 4px 16px rgba(0,0,0,.12);
      color:var(--pb-dark);animation:slideUp .2s ease;
    `;
    toast.textContent = message;
    document.body.appendChild(toast);
    setTimeout(() => toast.remove(), duration);
  }

  /* Buttons inside re-rendered markup are handled by delegation. */
  function handleAction(event) {
    const button = event.target.closest('button[data-action]');
    if (!button) return;
    const tokenId = Number(button.dataset.token);
    const actions = {
      'start': () => startService(tokenId),
      'complete': () => completeService(tokenId),
      'no-show': () => markNoShow(tokenId),
      'priority': () => setPriority(tokenId, button.dataset.reason),
      'choose-priority': () => openPriorityDialog(waitingTokens.find(t => t.id === tokenId)),
      'transfer-waiting': () => openTransferDialog(waitingTokens.find(t => t.id === tokenId)),
      'transfer-serving': () => {
        const note = document.getElementById(`condition-summary-${tokenId}`);
        openTransferDialog({ ...servingData, id: tokenId }, note ? note.value.trim() : '');
      },
      'close-dialog': () => button.closest('dialog').close(),
    };
    const action = actions[button.dataset.action];
    if (action) action();
  }

  function bindButtons() {
    document.addEventListener('click', handleAction);
    // The button says what it will do once a referral is chosen.
    document.addEventListener('change', event => {
      if (!event.target.id || !event.target.id.startsWith('complete-refer-')) return;
      const complete = document.getElementById('btn-complete');
      if (complete) {
        complete.innerHTML = event.target.value
          ? '<i class="ti ti-check"></i> Complete and refer'
          : '<i class="ti ti-check"></i> Mark complete';
      }
    });
    const callBtn = document.getElementById('btn-call-next');
    if (callBtn) callBtn.addEventListener('click', callNext);
    document.getElementById('priority-form')?.addEventListener('submit', submitPriority);
    document.getElementById('transfer-form')?.addEventListener('submit', submitTransfer);
  }

  function startHeartbeat() {
    setInterval(loadWaitingQueue, 30000);
  }

  return { init, callNext, startService, completeService, markNoShow, setPriority };
})();
