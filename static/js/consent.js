/* Consent gate for everything optional: our visit counter and Tawk.to chat.
 *
 * The counter (/api/hit) stores a path and a referrer hostname, no IP and no
 * cookie. It is still analytics, so it waits for a yes like the rest. Pages ship
 * it as <script type="text/plain" data-consent="analytics">, which a browser
 * does not run, and this file starts it after opt-in. Chat is a third party
 * that sets cookies. Each has its own question and its own stored answer.
 *
 * One gate covers two requirements. Global Privacy Control is a legally valid
 * opt-out of sale/sharing in California (CCPA/CPRA), Colorado and Connecticut,
 * so a GPC signal suppresses both AND the prompts. Asking someone who has
 * already broadcast "do not sell" is the dark pattern the law exists to stop.
 *
 * No consent state leaves the browser. The choice lives in localStorage, so
 * there is no profile to build and nothing to subpoena.
 *
 * Text is English or Spanish, following <html lang>, as lux-brand-kit/ga.js
 * does on the other Vipelex sites. Both halves set lang="es" on /es/ pages.
 */
(function () {
  'use strict';

  var cfg = window.__AG_CHAT;
  var T = /^es\b/i.test(document.documentElement.lang || '') ? {
    count: {
      title: 'Contador de visitas',
      body: 'Nos gustaría contar las páginas que abres: la dirección de la página y el ' +
        'sitio que te trajo aquí. No usa cookies ni guarda tu dirección IP. Permanece ' +
        'desactivado a menos que lo aceptes.',
      yes: 'Aceptar',
      no: 'Rechazar'
    },
    chat: {
      title: 'Chat en vivo',
      body: 'Nuestro chat lo opera Tawk.to, que usa sus propias cookies. Permanece ' +
        'desactivado hasta que lo actives. Todo lo demás en este sitio funciona sin ' +
        'cookies ni rastreo.',
      yes: 'Activar el chat',
      no: 'No, gracias'
    },
    privacy: 'Política de privacidad', privacyHref: '/es/privacy'
  } : {
    count: {
      title: 'Visit counter',
      body: 'We would like to count the pages you open: the page address and the site ' +
        'that sent you here. It sets no cookies and does not store your IP address. ' +
        'It stays off unless you accept.',
      yes: 'Accept',
      no: 'Reject'
    },
    chat: {
      title: 'Live chat',
      body: 'Our chat widget is run by Tawk.to and sets its own cookies. It stays off ' +
        'until you say so. Everything else here runs without cookies or tracking.',
      yes: 'Turn on chat',
      no: 'No thanks'
    },
    privacy: 'Privacy policy', privacyHref: '/privacy'
  };

  // Standing opt-out. Never prompt, never load.
  if (navigator.globalPrivacyControl === true) return;

  function counters() {
    return document.querySelectorAll('script[type="text/plain"][data-consent="analytics"]');
  }

  // Swap each inert tagged script for a real one, which the browser then runs.
  function startCounter() {
    counters().forEach(function (old) {
      var s = document.createElement('script');
      s.textContent = old.textContent;
      old.replaceWith(s);
    });
  }

  function loadChat() {
    var s = document.createElement('script');
    s.async = true;
    s.src = 'https://embed.tawk.to/' + cfg.p + '/' + cfg.w;
    s.charset = 'UTF-8';
    s.setAttribute('crossorigin', '*');
    document.head.appendChild(s);
  }

  function remember(key, value) {
    try { localStorage.setItem(key, value); } catch (e) { /* private mode */ }
  }
  function recall(key) {
    try { return localStorage.getItem(key); } catch (e) { return null; }
  }

  // One question at a time, and only about what this page actually has.
  var queue = [];
  function next() {
    var q = queue.shift();
    if (!q) return;
    var stored = recall(q.key);
    if (stored !== 'yes' && stored !== 'no') return ask(q);
    if (stored === 'yes') q.start();
    next();
  }

  function ask(q) {
    var box = document.createElement('div');
    box.className = 'consent-box';
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-labelledby', 'consent-title');
    box.innerHTML =
      '<p id="consent-title" class="consent-title">' + q.t.title + '</p>' +
      '<p class="consent-body">' + q.t.body +
        ' <a href="' + T.privacyHref + '">' + T.privacy + '</a></p>' +
      '<div class="consent-actions">' +
        '<button type="button" class="consent-btn consent-btn-yes">' + q.t.yes + '</button>' +
        '<button type="button" class="consent-btn consent-btn-no">' + q.t.no + '</button>' +
      '</div>';

    function answer(value) {
      remember(q.key, value);
      box.remove();
      document.removeEventListener('keydown', onKey);
      if (value === 'yes') q.start();
      next();
    }
    function onKey(e) {
      // Escape declines. The privacy-preserving option is the safe default.
      if (e.key === 'Escape') answer('no');
    }

    box.querySelector('.consent-btn-yes').addEventListener('click', function () { answer('yes'); });
    box.querySelector('.consent-btn-no').addEventListener('click', function () { answer('no'); });
    document.addEventListener('keydown', onKey);

    document.body.appendChild(box);
  }

  function start() {
    if (counters().length) queue.push({ key: 'ag-count-consent', t: T.count, start: startCounter });
    if (cfg && cfg.p && cfg.w) queue.push({ key: 'ag-chat-consent', t: T.chat, start: loadChat });
    next();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
})();
