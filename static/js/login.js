(() => {
  const card = document.getElementById('portalCard');
  const signinPane = document.getElementById('signinPane');
  const signupPane = document.getElementById('signupPane');
  const curtainSignin = document.getElementById('curtainSignin');
  const curtainSignup = document.getElementById('curtainSignup');
  const mobileWipe = document.getElementById('mobileWipe');
  const signinForm = document.getElementById('signinForm');
  const signupForm = document.getElementById('signupForm');
  const signinStatus = document.getElementById('signinStatus');
  const signupStatus = document.getElementById('signupStatus');
  const forgotBtn = document.getElementById('forgotBtn');

  const SWAP_AT_MS = 275;
  const SETTLE_MS = 620;
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  const mobileBp = window.matchMedia('(max-width: 767px)');

  let isSwitching = false;
  let swapTimer = null;
  let settleTimer = null;
  let rafA = null;
  let rafB = null;
  let activeMobileAnim = null;

  function setInertForMode(mode) {
    const isSignin = mode === 'signin';
    signinPane.inert = !isSignin;
    curtainSignin.inert = !isSignin;
    signupPane.inert = isSignin;
    curtainSignup.inert = isSignin;
  }

  function clearPendingTransitions() {
    isSwitching = false;
    window.clearTimeout(swapTimer);
    window.clearTimeout(settleTimer);
    cancelAnimationFrame(rafA);
    cancelAnimationFrame(rafB);
    activeMobileAnim?.cancel();
    activeMobileAnim = null;
    signinPane.classList.remove('is-leaving', 'is-staging');
    signupPane.classList.remove('is-leaving', 'is-staging');
    curtainSignin.classList.remove('is-leaving', 'is-staging');
    curtainSignup.classList.remove('is-leaving', 'is-staging');
  }

  function clearBanner(banner) {
    banner.className = 'status-banner';
    banner.textContent = '';
  }

  function showBanner(banner, type, message) {
    banner.className = `status-banner is-visible status-banner--${type}`;
    banner.innerHTML = '';

    const svgNS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(svgNS, 'svg');
    svg.setAttribute('width', '17');
    svg.setAttribute('height', '17');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '2.2');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.setAttribute('aria-hidden', 'true');

    if (type === 'confirmed') {
      const p1 = document.createElementNS(svgNS, 'path');
      p1.setAttribute('d', 'M22 11.08V12a10 10 0 1 1-5.93-9.14');
      const p2 = document.createElementNS(svgNS, 'polyline');
      p2.setAttribute('points', '22 4 12 14.01 9 11.01');
      svg.append(p1, p2);
    } else {
      const c = document.createElementNS(svgNS, 'circle');
      c.setAttribute('cx', '12');
      c.setAttribute('cy', '12');
      c.setAttribute('r', '10');
      const l1 = document.createElementNS(svgNS, 'line');
      l1.setAttribute('x1', '12');
      l1.setAttribute('y1', '8');
      l1.setAttribute('x2', '12');
      l1.setAttribute('y2', '12');
      const l2 = document.createElementNS(svgNS, 'line');
      l2.setAttribute('x1', '12');
      l2.setAttribute('y1', '16');
      l2.setAttribute('x2', '12.01');
      l2.setAttribute('y2', '16');
      svg.append(c, l1, l2);
    }

    const span = document.createElement('span');
    span.textContent = message;
    banner.append(svg, span);
  }

  function focusIncomingSafely(mode) {
    const active = document.activeElement;
    const focusInsidePortal = active && card.contains(active);
    if (!focusInsidePortal && active && active !== document.body) return;
    const firstInput =
      mode === 'signup'
        ? document.getElementById('signup-username')
        : document.getElementById('signin-username');
    firstInput?.focus({ preventScroll: true });
  }

  function clearFormValidation(form) {
    form.querySelectorAll('input:not([type="hidden"])').forEach((input) => {
      delete input.dataset.dirty;
      input.removeAttribute('aria-invalid');
      const errorEl = document.getElementById(`${input.id}-error`);
      if (errorEl) {
        errorEl.querySelector('span').textContent = '';
        errorEl.classList.remove('is-visible');
      }
    });
  }

  function switchMode(nextMode) {
    const fromMode = card.dataset.mode;
    if (isSwitching || nextMode === fromMode) return;

    clearBanner(signinStatus);
    clearBanner(signupStatus);
    clearFormValidation(signinForm);
    clearFormValidation(signupForm);
    clearPendingTransitions();
    isSwitching = true;

    if (reducedMotion.matches) {
      card.dataset.curtain = nextMode;
      card.dataset.mode = nextMode;
      setInertForMode(nextMode);
      isSwitching = false;
      focusIncomingSafely(nextMode);
      return;
    }

    const outPane = fromMode === 'signin' ? signinPane : signupPane;
    const outCurtain = fromMode === 'signin' ? curtainSignin : curtainSignup;
    const inPane = nextMode === 'signin' ? signinPane : signupPane;
    const inCurtain = nextMode === 'signin' ? curtainSignin : curtainSignup;

    // Launch continuous GPU curtain motion (100% compositor transform + opacity)
    card.dataset.curtain = nextMode;
    outPane.classList.add('is-leaving');
    outCurtain.classList.add('is-leaving');

    if (mobileBp.matches && typeof mobileWipe.animate === 'function') {
      activeMobileAnim = mobileWipe.animate(
        [
          { transform: 'translate3d(0, -104%, 0)' },
          { transform: 'translate3d(0, 0%, 0)', offset: 0.42 },
          { transform: 'translate3d(0, 0%, 0)', offset: 0.56 },
          { transform: 'translate3d(0, -104%, 0)' }
        ],
        {
          duration: 560,
          easing: 'cubic-bezier(0.65, 0, 0.35, 1)',
          fill: 'none'
        }
      );
    }

    // Swap mode + inert invisibly while moving curtain spans 100% of card
    swapTimer = window.setTimeout(() => {
      outPane.classList.remove('is-leaving');
      outCurtain.classList.remove('is-leaving');

      inPane.classList.add('is-staging');
      inCurtain.classList.add('is-staging');

      card.dataset.mode = nextMode;
      setInertForMode(nextMode);

      // Double rAF triggers staggered reveal without synchronous reflow
      rafA = requestAnimationFrame(() => {
        rafB = requestAnimationFrame(() => {
          inPane.classList.remove('is-staging');
          inCurtain.classList.remove('is-staging');
        });
      });
    }, SWAP_AT_MS);

    settleTimer = window.setTimeout(() => {
      isSwitching = false;
      focusIncomingSafely(nextMode);
    }, SETTLE_MS);
  }

  // Keep the inert state in sync with the server-rendered mode.
  setInertForMode(card.dataset.mode);

  document.querySelectorAll('[data-switch]').forEach((btn) => {
    btn.addEventListener('click', () => {
      switchMode(btn.dataset.switch);
    });
  });

  document.querySelectorAll('[data-oauth]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const provider = btn.dataset.oauth;
      const banner = btn.dataset.target === 'signup' ? signupStatus : signinStatus;
      showBanner(banner, 'confirmed', `${provider} sign-in is not set up yet.`);
    });
  });

  // Static SVG password visibility toggles
  document.querySelectorAll('[data-toggle-target]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const input = document.getElementById(btn.dataset.toggleTarget);
      const showing = input.type === 'text';
      input.type = showing ? 'password' : 'text';
      btn.setAttribute('aria-pressed', String(!showing));
      btn.setAttribute('aria-label', showing ? 'Show password' : 'Hide password');
      btn.querySelector('.icon-eye-open').classList.toggle('is-hidden', !showing);
      btn.querySelector('.icon-eye-closed').classList.toggle('is-hidden', showing);
    });
  });

  function getValidationMessage(input) {
    if (input.validity.valueMissing) return 'This field is required.';
    if (input.validity.typeMismatch && input.type === 'email') return 'Enter a valid email address.';
    if (input.validity.tooShort) return `Must be at least ${input.minLength} characters.`;
    if (input.validity.tooLong) return `Must be ${input.maxLength} characters or fewer.`;
    if (input.validity.patternMismatch) return 'Use 3 to 24 letters, numbers, or underscores.';
    return '';
  }

  function validateField(input) {
    const errorEl = document.getElementById(`${input.id}-error`);
    if (!errorEl) return true;
    const textEl = errorEl.querySelector('span');
    const message = getValidationMessage(input);
    if (message) {
      input.setAttribute('aria-invalid', 'true');
      textEl.textContent = message;
      errorEl.classList.add('is-visible');
      return false;
    }
    input.removeAttribute('aria-invalid');
    textEl.textContent = '';
    errorEl.classList.remove('is-visible');
    return true;
  }

  document.querySelectorAll('.auth-form input:not([type="hidden"])').forEach((input) => {
    input.addEventListener('blur', (e) => {
      if (e.relatedTarget?.closest('[data-switch], #forgotBtn')) return;
      if (input.dataset.dirty !== 'true') return;
      validateField(input);
    });
    input.addEventListener('input', () => {
      input.dataset.dirty = 'true';
      if (input.getAttribute('aria-invalid') === 'true') {
        validateField(input);
      }
    });
  });

  function bindSubmit(form, banner, message) {
    form.addEventListener('submit', (e) => {
      e.preventDefault();
      clearBanner(banner);
      const inputs = [...form.querySelectorAll('input:not([type="hidden"])')];
      const results = inputs.map(validateField);
      if (results.includes(false)) {
        const firstInvalid = inputs.find((el) => el.getAttribute('aria-invalid') === 'true');
        firstInvalid?.focus();
        showBanner(banner, 'error', message);
        return;
      }
      // Valid input: send the form to Flask, which signs the user in and redirects.
      form.submit();
    });
  }

  bindSubmit(signinForm, signinStatus, 'Please fill in the highlighted fields.');
  bindSubmit(signupForm, signupStatus, 'Please fill in all required fields accurately.');

  forgotBtn.addEventListener('click', () => {
    showBanner(signinStatus, 'confirmed', 'Password reset is not available yet.');
  });
})();
