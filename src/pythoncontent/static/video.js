(() => {
  const button = document.getElementById('play-video');
  const player = document.getElementById('video-player');
  if (!button || !player) return;
  button.disabled = false;
  button.addEventListener('click', () => {
    player.src = player.dataset.src;
    player.hidden = false;
    button.remove();
    player.focus();
  }, {once: true});
})();
