/* Nira theme handling: light, dark, or follow the system setting. */
(function () {
  'use strict';

  var STORAGE_KEY = 'nira-theme';
  var CHOICES = ['light', 'dark', 'system'];
  var root = document.documentElement;
  var media = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;

  function readChoice() {
    try {
      var value = window.localStorage.getItem(STORAGE_KEY);
      return CHOICES.indexOf(value) !== -1 ? value : 'system';
    } catch (error) {
      return 'system';
    }
  }

  function resolveChoice(choice) {
    if (choice === 'dark') return 'dark';
    if (choice === 'light') return 'light';
    return media && media.matches ? 'dark' : 'light';
  }

  function updateControls() {
    var choice = readChoice();
    document.querySelectorAll('[data-theme-choice]').forEach(function (button) {
      var active = button.getAttribute('data-theme-choice') === choice;
      button.classList.toggle('active', active);
      button.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
    var toggles = document.querySelectorAll('[data-theme-toggle]');
    toggles.forEach(function (button) {
      var next = root.dataset.theme === 'dark' ? 'light' : 'dark';
      button.setAttribute('aria-label', 'Switch to ' + next + ' theme');
      button.setAttribute('title', 'Switch to ' + next + ' theme');
    });
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', root.dataset.theme === 'dark' ? '#0d1015' : '#f7f7f4');
  }

  function applyTheme(choice) {
    var resolved = resolveChoice(choice);
    root.dataset.theme = resolved;
    root.dataset.bsTheme = resolved;
    root.dataset.themeChoice = choice;
    root.style.colorScheme = resolved;
    updateControls();
  }

  function setTheme(choice) {
    if (CHOICES.indexOf(choice) === -1) choice = 'system';
    try {
      window.localStorage.setItem(STORAGE_KEY, choice);
    } catch (error) {
      /* Storage may be disabled; the theme still applies for this page. */
    }
    applyTheme(choice);
  }

  function toggleTheme() {
    setTheme(root.dataset.theme === 'dark' ? 'light' : 'dark');
  }

  // Apply as early as possible to avoid a flash of the wrong theme.
  applyTheme(readChoice());

  if (media) {
    var onSystemChange = function () {
      if (readChoice() === 'system') applyTheme('system');
    };
    if (media.addEventListener) media.addEventListener('change', onSystemChange);
    else if (media.addListener) media.addListener(onSystemChange);
  }

  document.addEventListener('DOMContentLoaded', function () {
    document.querySelectorAll('[data-theme-toggle]').forEach(function (button) {
      button.addEventListener('click', toggleTheme);
    });
    document.querySelectorAll('[data-theme-choice]').forEach(function (button) {
      button.addEventListener('click', function () {
        setTheme(button.getAttribute('data-theme-choice'));
      });
    });
    updateControls();
  });

  window.NiraTheme = {
    getChoice: readChoice,
    getResolved: function () { return root.dataset.theme; },
    set: setTheme,
    toggle: toggleTheme
  };
})();
