(() => {
  const form = document.getElementById('contact-form');
  const previewButton = document.getElementById('preview-message');
  const dialog = document.getElementById('contact-preview');
  const closeButton = document.getElementById('close-preview');
  if (!form || !previewButton || !dialog || !closeButton) return;

  // Also block implicit form submission; all message handling stays in this page.
  form.addEventListener('submit', (event) => event.preventDefault());
  previewButton.addEventListener('click', () => {
    if (!form.reportValidity()) return;
    document.getElementById('preview-name').textContent = form.elements.namedItem('name').value || 'Not provided';
    document.getElementById('preview-email').textContent = form.elements.namedItem('email').value;
    document.getElementById('preview-subject').textContent = form.elements.namedItem('subject').value;
    document.getElementById('preview-body').textContent = form.elements.namedItem('message').value;
    dialog.showModal();
  });
  closeButton.addEventListener('click', () => dialog.close());
})();
