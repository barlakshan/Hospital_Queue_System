/* =====================================================
   Hospital queue — behaviour shared by every staff page.
   (The page policy forbids inline handlers, so pages opt in
   with data-* attributes instead.)
   ===================================================== */

/* ── Confirmation before destructive actions ──
   <form data-confirm="Deactivate Jane?"
         data-confirm-title="Deactivate user?"      (optional)
         data-confirm-detail="They can be reactivated later."   (optional)
         data-confirm-button="Deactivate">           (optional)
   Uses the shared <dialog id="confirm-dialog"> when the page has it, and the
   browser's own prompt otherwise. */
(() => {
  const dialog = document.getElementById('confirm-dialog');
  let pending = null;

  function slot(name) {
    return dialog.querySelector(`[data-slot="${name}"]`);
  }

  document.addEventListener('submit', event => {
    const form = event.target;
    const question = form.dataset.confirm;
    if (!question || form.dataset.confirmed === 'yes') return;
    event.preventDefault();
    if (!dialog || typeof dialog.showModal !== 'function') {
      if (window.confirm(question)) submit(form, event.submitter);
      return;
    }
    pending = { form, submitter: event.submitter };
    slot('title').textContent = form.dataset.confirmTitle || 'Are you sure?';
    slot('message').textContent = question;
    slot('detail').textContent = form.dataset.confirmDetail || '';
    slot('detail').hidden = !form.dataset.confirmDetail;
    slot('confirm').textContent = form.dataset.confirmButton || 'Confirm';
    dialog.returnValue = '';
    dialog.showModal();
  });

  // Submit as the user asked, keeping the clicked button's name/value.
  function submit(form, submitter) {
    form.dataset.confirmed = 'yes';
    if (typeof form.requestSubmit === 'function') form.requestSubmit(submitter || undefined);
    else form.submit();
    // requestSubmit runs synchronously: ask again next time (e.g. if the
    // browser's own validation stopped this submission).
    delete form.dataset.confirmed;
  }

  if (dialog) {
    dialog.addEventListener('close', () => {
      if (dialog.returnValue === 'yes' && pending) submit(pending.form, pending.submitter);
      pending = null;
    });
  }
})();

/* ── Dialogs opened from a button ──
   <button data-open-dialog="some-id"> opens <dialog id="some-id">;
   a [data-close-dialog] button inside it, Escape, or a click on the
   backdrop closes it. */
document.addEventListener('click', event => {
  const opener = event.target.closest('[data-open-dialog]');
  if (opener) {
    const dialog = document.getElementById(opener.dataset.openDialog);
    if (dialog && typeof dialog.showModal === 'function') dialog.showModal();
    return;
  }
  const closer = event.target.closest('[data-close-dialog]');
  if (closer) {
    const dialog = closer.closest('dialog');
    if (dialog) dialog.close();
    return;
  }
  // A click on the dialog element itself, outside its box, is the backdrop.
  const target = event.target;
  if (target instanceof HTMLDialogElement && target.open) {
    const box = target.getBoundingClientRect();
    const inside = event.clientX >= box.left && event.clientX <= box.right
      && event.clientY >= box.top && event.clientY <= box.bottom;
    if (!inside) target.close();
  }
});

/* ── Sidebar on small screens ── */
(() => {
  const toggle = document.getElementById('pb-nav-toggle');
  if (!toggle) return;

  function setOpen(open) {
    document.body.classList.toggle('pb-nav-open', open);
    toggle.setAttribute('aria-expanded', String(open));
    toggle.setAttribute('aria-label', open ? 'Close menu' : 'Open menu');
  }

  toggle.addEventListener('click', () => setOpen(!document.body.classList.contains('pb-nav-open')));
  // Tapping outside the menu, or pressing Escape, closes it.
  document.addEventListener('click', event => {
    if (document.body.classList.contains('pb-nav-open')
        && !event.target.closest('#pb-sidebar, #pb-nav-toggle')) setOpen(false);
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') setOpen(false);
  });
})();
