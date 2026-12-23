/* Lightweight weather-sky atmosphere: a few CSS layers, no canvas or particle loop. */
(() => {
  'use strict';

  const root = document.documentElement;
  const body = document.body;
  const container = document.createElement('div');
  container.id = 'bg-canvas';
  container.setAttribute('aria-hidden', 'true');

  const elements = [
    ['sky-glow', ''],
    ['sky-celestial sun', ''],
    ['sky-celestial moon', ''],
    ['sky-cloud cloud-a', ''],
    ['sky-cloud cloud-b', ''],
    ['sky-haze', ''],
    ['aurora-ribbon ribbon-a', ''],
    ['aurora-ribbon ribbon-b', ''],
    ['aurora-ribbon ribbon-c', ''],
  ];
  for (const [className] of elements) {
    const layer = document.createElement('div');
    layer.className = className;
    container.appendChild(layer);
  }
  body.prepend(container);

  function updateSkyPeriod() {
    const parts = new Intl.DateTimeFormat('en-US', {
      timeZone: 'Asia/Tehran', hour: '2-digit', hourCycle: 'h23',
    }).formatToParts(new Date());
    const hour = Number(parts.find(part => part.type === 'hour')?.value || 12);
    const period = hour >= 6 && hour < 17 ? 'day' : hour >= 17 && hour < 20 ? 'dusk' : 'night';
    root.dataset.skyPeriod = period;
    const art = document.querySelector('.weather-hero-art');
    if (art) art.src = period === 'night' ? 'assets/weather/moon-cloud.svg' : 'assets/weather/sun-cloud.svg';
  }

  updateSkyPeriod();
  window.setInterval(updateSkyPeriod, 10 * 60 * 1000);

  // ReactBits-inspired spotlight tracking, implemented without a React runtime.
  // One animation-frame update at most; disabled for reduced-motion preferences.
  const reducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
  if (!reducedMotion && !('ontouchstart' in window)) {
    let pendingFrame = 0;
    document.addEventListener('pointermove', (event) => {
      if (pendingFrame) return;
      pendingFrame = window.requestAnimationFrame(() => {
        pendingFrame = 0;
        const x = Math.round((event.clientX / Math.max(1, window.innerWidth)) * 100);
        const y = Math.round((event.clientY / Math.max(1, window.innerHeight)) * 100);
        root.style.setProperty('--pointer-x', `${x}%`);
        root.style.setProperty('--pointer-y', `${y}%`);
        const panel = event.target?.closest?.('.glass-panel, .hero-card, .quick-status');
        if (panel) {
          const rect = panel.getBoundingClientRect();
          panel.style.setProperty('--mouse-x', `${Math.round(((event.clientX - rect.left) / Math.max(1, rect.width)) * 100)}%`);
          panel.style.setProperty('--mouse-y', `${Math.round(((event.clientY - rect.top) / Math.max(1, rect.height)) * 100)}%`);
        }
      });
    }, { passive: true });
  }
  document.addEventListener('visibilitychange', () => {
    root.classList.toggle('page-hidden', document.hidden);
    if (!document.hidden) updateSkyPeriod();
  }, { passive: true });
})();
