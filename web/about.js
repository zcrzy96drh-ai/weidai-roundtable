(function() {
  const aboutModal = document.getElementById('aboutModal');
  const aboutContent = document.getElementById('aboutContent');

  // B1 · N-13：弹窗键盘可达性——打开时焦点移入、Esc 关闭、关闭后归还焦点
  let _aboutOpener = null;
  new MutationObserver(() => {
    if (aboutModal.classList.contains('show')) {
      if (!_aboutOpener) _aboutOpener = document.getElementById('btnAbout');
      const x = aboutModal.querySelector('.modal-x');
      if (x && !aboutModal.contains(document.activeElement)) x.focus();
    } else if (_aboutOpener) {
      const back = _aboutOpener;
      _aboutOpener = null;
      if (document.body.contains(back)) back.focus();
    }
  }).observe(aboutModal, { attributes: true, attributeFilter: ['class'] });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && aboutModal.classList.contains('show')) {
      aboutModal.classList.remove('show');
    }
  });
  document.addEventListener('click', (e) => {
    if (e.target.classList.contains('btn-close-modal') || e.target.classList.contains('modal-overlay')) {
      aboutModal.classList.remove('show');
    }
  });

  // 关于：仅显示版本号（数据源 /api/license-info，master 恒为直通）
  document.getElementById('btnAbout')?.addEventListener('click', async () => {
    try {
      const r = await fetch('/api/license-info');
      if (!r.ok) return;
      const d = await r.json();
      const ver = d.version || d.build_id || '-';
      aboutContent.innerHTML = '<div style="display:flex;justify-content:space-between;padding:4px 0;border-bottom:1px solid var(--border,#f0f0f0)"><span style="color:var(--text-muted,#666)">版本</span><span>' + escapeHtml(ver) + '</span></div>';
      aboutModal.classList.add('show');
    } catch(e) { console.error(e); }
  });
})();
