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
  document.addEventListener('visibilitychange', () => {
    root.classList.toggle('page-hidden', document.hidden);
    if (!document.hidden) updateSkyPeriod();
  }, { passive: true });
})();
