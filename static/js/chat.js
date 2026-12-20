/* Nira chat workspace: conversations, streaming, markdown, and message actions. */
(function () {
  'use strict';

  var bootstrapNode = document.getElementById('bootstrapData');
  var bootstrap = bootstrapNode ? JSON.parse(bootstrapNode.textContent) : {};
  var csrfMeta = document.querySelector('meta[name="csrf-token"]');
  var CSRF = csrfMeta ? csrfMeta.getAttribute('content') : '';
  var MAX_MESSAGE_CHARS = 8000;
  var ACTIVE_DOC_STATUSES = ['uploading', 'processing', 'embedding'];

  var els = {
    appShell: document.getElementById('appShell'),
    sidebar: document.getElementById('sidebar'),
    sidebarOverlay: document.getElementById('sidebarOverlay'),
    sidebarToggleBtn: document.getElementById('sidebarToggleBtn'),
    sidebarCloseBtn: document.getElementById('sidebarCloseBtn'),
    newChatBtn: document.getElementById('newChatBtn'),
    conversationSearch: document.getElementById('conversationSearch'),
    conversationList: document.getElementById('conversationList'),
    conversationCount: document.getElementById('conversationCount'),
    conversationTitle: document.getElementById('conversationTitle'),
    topbarSub: document.getElementById('topbarSub'),
    exportBtn: document.getElementById('exportBtn'),
    exportMd: document.getElementById('exportMd'),
    exportTxt: document.getElementById('exportTxt'),
    clearChatBtn: document.getElementById('clearChatBtn'),
    llmBanner: document.getElementById('llmBanner'),
    chatScroll: document.getElementById('chatScroll'),
    welcomeScreen: document.getElementById('welcomeScreen'),
    welcomeEyebrow: document.getElementById('welcomeEyebrow'),
    welcomeTitle: document.getElementById('welcomeTitle'),
    welcomeCopy: document.getElementById('welcomeCopy'),
    suggestionGrid: document.getElementById('suggestionGrid'),
    emptyDocDrop: document.getElementById('emptyDocDrop'),
    welcomeDocNote: document.getElementById('welcomeDocNote'),
    messages: document.getElementById('messages'),
    attachmentChips: document.getElementById('attachmentChips'),
    composerForm: document.getElementById('composerForm'),
    composerAttachBtn: document.getElementById('composerAttachBtn'),
    messageInput: document.getElementById('messageInput'),
    sendBtn: document.getElementById('sendBtn'),
    composerModeHint: document.getElementById('composerModeHint'),
    dropOverlay: document.getElementById('dropOverlay'),
    toastStack: document.getElementById('toastStack'),
    renameModal: document.getElementById('renameModal'),
    renameForm: document.getElementById('renameForm'),
    renameInput: document.getElementById('renameInput'),
    renameSaveBtn: document.getElementById('renameSaveBtn'),
    confirmModal: document.getElementById('confirmModal'),
    confirmTitle: document.getElementById('confirmTitle'),
    confirmMessage: document.getElementById('confirmMessage'),
    confirmOkBtn: document.getElementById('confirmOkBtn'),
    settingsLlmStatus: document.getElementById('settingsLlmStatus'),
    settingsLlmBadge: document.getElementById('settingsLlmBadge'),
    settingsUploadLimit: document.getElementById('settingsUploadLimit')
  };

  var state = {
    user: bootstrap.user || { username: 'You', email: '', initials: 'U' },
    llm: bootstrap.llm || { configured: false, model: '', provider: '' },
    conversationId: bootstrap.conversation_id || null,
    conversation: null,
    conversations: [],
    messages: [],
    activeMode: bootstrap.conversation_mode === 'document' ? 'document' : 'general',
    busy: false,
    controller: null,
    runId: 0,
    loadSeq: 0,
    streaming: null,
    autoScroll: true,
    searchQuery: '',
    searchTimer: null,
    conversationsRequestId: 0,
    renameTargetId: null,
    lastSuggestionMode: null
  };

  var mobileQuery = window.matchMedia ? window.matchMedia('(max-width: 991.98px)') : { matches: false };
  var streamFrame = null;

  function ApiError(message, status, code) {
    this.name = 'ApiError';
    this.message = message;
    this.status = status || 0;
    this.code = code || '';
  }
  ApiError.prototype = Object.create(Error.prototype);
  ApiError.prototype.constructor = ApiError;

  // ---------------------------------------------------------------------
  // Basic helpers
  // ---------------------------------------------------------------------

  function escapeHtml(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#039;');
  }

  async function parseJsonSafe(response) {
    try { return await response.json(); } catch (error) { return null; }
  }

  function toast(message, type) {
    type = type || 'info';
    if (!els.toastStack) return;
    var icons = {
      success: 'bi-check-circle-fill',
      error: 'bi-exclamation-triangle-fill',
      warning: 'bi-exclamation-circle-fill',
      info: 'bi-info-circle-fill'
    };
    var item = document.createElement('div');
    item.className = 'app-toast app-toast-' + type;
    item.setAttribute('role', type === 'error' ? 'alert' : 'status');
    var icon = document.createElement('i');
    icon.className = 'bi ' + (icons[type] || icons.info);
    var text = document.createElement('span');
    text.textContent = message;
    var close = document.createElement('button');
    close.type = 'button';
    close.className = 'app-toast-close';
    close.setAttribute('aria-label', 'Dismiss notification');
    close.innerHTML = '<i class="bi bi-x-lg"></i>';
    item.append(icon, text, close);

    var removed = false;
    function dismiss() {
      if (removed) return;
      removed = true;
      item.classList.add('is-leaving');
      window.setTimeout(function () { item.remove(); }, 220);
    }
    close.addEventListener('click', dismiss);
    els.toastStack.appendChild(item);
    while (els.toastStack.children.length > 4) els.toastStack.firstElementChild.remove();
    window.setTimeout(dismiss, type === 'error' ? 6500 : 4200);
  }

  async function copyText(text) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch (error) { /* Fall through to the legacy path. */ }
    var area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.top = '-1000px';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.focus();
    area.select();
    var ok = false;
    try { ok = document.execCommand('copy'); } catch (error) { ok = false; }
    area.remove();
    return ok;
  }

  function formatTimestamp(iso) {
    if (!iso) return 'Just now';
    var date = new Date(iso);
    if (isNaN(date.getTime())) return 'Just now';
    var now = new Date();
    var time = date.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    if (date.toDateString() === now.toDateString()) return time;
    if (date.getFullYear() === now.getFullYear()) {
      return date.toLocaleDateString([], { month: 'short', day: 'numeric' }) + ', ' + time;
    }
    return date.toLocaleDateString([], { year: 'numeric', month: 'short', day: 'numeric' });
  }

  function relativeTime(iso) {
    if (!iso) return '';
    var date = new Date(iso);
    if (isNaN(date.getTime())) return '';
    var seconds = Math.max(0, (Date.now() - date.getTime()) / 1000);
    if (seconds < 60) return 'Just now';
    if (seconds < 3600) return Math.floor(seconds / 60) + 'm ago';
    if (seconds < 86400) return Math.floor(seconds / 3600) + 'h ago';
    if (seconds < 172800) return 'Yesterday';
    if (date.getFullYear() === new Date().getFullYear()) {
      return date.toLocaleDateString([], { month: 'short', day: 'numeric' });
    }
    return date.toLocaleDateString([], { year: 'numeric', month: 'short', day: 'numeric' });
  }

  async function apiFetch(url, options) {
    options = options || {};
    var opts = {
      method: options.method || 'GET',
      credentials: 'same-origin',
      headers: Object.assign({ 'Accept': 'application/json' }, options.headers || {})
    };
    if (options.signal) opts.signal = options.signal;
    if (options.body !== undefined) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = typeof options.body === 'string' ? options.body : JSON.stringify(options.body);
    }
    if (opts.method !== 'GET' && opts.method !== 'HEAD') opts.headers['X-CSRF-Token'] = CSRF;

    var response;
    try {
      response = await fetch(url, opts);
    } catch (error) {
      if (error && error.name === 'AbortError') throw error;
      throw new ApiError('Could not reach the server. Check your connection and try again.', 0, 'network');
    }
    var data = await parseJsonSafe(response);
    if (!response.ok) {
      if (response.status === 401) {
        toast('Your session has ended. Redirecting to sign in…', 'error');
        window.setTimeout(function () { window.location.assign('/login'); }, 1200);
      }
      throw new ApiError((data && data.error) || 'The request could not be completed.', response.status, data && data.code);
    }
    return data || {};
  }

  function getMessage(id) {
    for (var i = 0; i < state.messages.length; i += 1) {
      if (String(state.messages[i].id) === String(id)) return state.messages[i];
    }
    return null;
  }

  function getLatestUserMessage() {
    for (var i = state.messages.length - 1; i >= 0; i -= 1) {
      if (state.messages[i].role === 'user') return state.messages[i];
    }
    return null;
  }

  function findRow(id) {
    var rows = els.messages.querySelectorAll('.message-row');
    for (var i = 0; i < rows.length; i += 1) {
      if (rows[i].dataset.temp !== 'true' && String(rows[i].dataset.messageId) === String(id)) return rows[i];
    }
    return null;
  }

  function readyDocuments() {
    var docs = (window.NiraUpload && NiraUpload.documents) || [];
    return docs.filter(function (doc) { return doc.status === 'completed'; });
  }

  function isCurrentRun(run) {
    return !!(run && state.runId === run.runId);
  }

  // ---------------------------------------------------------------------
  // Markdown and code blocks
  // ---------------------------------------------------------------------

  if (window.marked && typeof window.marked.setOptions === 'function') {
    window.marked.setOptions({ gfm: true, breaks: true });
  }

  function renderMarkdown(text) {
    var source = text || '';
    if (!window.marked || !window.DOMPurify) {
      return escapeHtml(source).replace(/\n/g, '<br>');
    }
    var raw;
    try {
      raw = window.marked.parse(source);
    } catch (error) {
      return escapeHtml(source).replace(/\n/g, '<br>');
    }
    var clean = window.DOMPurify.sanitize(raw, {
      USE_PROFILES: { html: true },
      FORBID_TAGS: ['style', 'form', 'input', 'button', 'textarea', 'select', 'option', 'iframe', 'object', 'embed', 'svg', 'math'],
      FORBID_ATTR: ['style', 'id', 'name', 'contenteditable', 'formaction']
    });
    var template = document.createElement('template');
    template.innerHTML = clean;

    template.content.querySelectorAll('pre').forEach(function (pre) {
      var code = pre.querySelector('code');
      if (!code) return;
      var language = 'code';
      for (var i = 0; i < code.classList.length; i += 1) {
        if (code.classList[i].indexOf('language-') === 0) {
          language = code.classList[i].slice(9);
          break;
        }
      }
      if (window.hljs) {
        try { window.hljs.highlightElement(code); } catch (error) { /* Keep the plain code. */ }
      }
      var wrapper = document.createElement('div');
      wrapper.className = 'code-block';
      var header = document.createElement('div');
      header.className = 'code-header';
      var lang = document.createElement('span');
      lang.className = 'code-lang';
      lang.textContent = language;
      var button = document.createElement('button');
      button.type = 'button';
      button.className = 'code-copy-btn';
      button.setAttribute('data-code-copy', 'true');
      button.setAttribute('aria-label', 'Copy code');
      button.innerHTML = '<i class="bi bi-clipboard"></i><span>Copy</span>';
      header.append(lang, button);
      pre.parentNode.insertBefore(wrapper, pre);
      wrapper.append(header, pre);
    });

    template.content.querySelectorAll('table').forEach(function (table) {
      var wrap = document.createElement('div');
      wrap.className = 'table-wrap';
      table.parentNode.insertBefore(wrap, table);
      wrap.appendChild(table);
    });

    template.content.querySelectorAll('a').forEach(function (link) {
      link.setAttribute('target', '_blank');
      link.setAttribute('rel', 'noopener noreferrer nofollow');
    });
    return template.innerHTML;
  }

  function typingMarkup(label) {
    return '<span class="typing-indicator" role="status"><span class="typing-dots" aria-hidden="true"><i></i><i></i><i></i></span><span class="typing-label">' +
      escapeHtml(label || 'Thinking…') + '</span></span>';
  }

  // ---------------------------------------------------------------------
  // Composer, welcome screen, and modes
  // ---------------------------------------------------------------------

  function autoResize() {
    var input = els.messageInput;
    if (!input) return;
    input.style.height = 'auto';
    var next = Math.min(Math.max(input.scrollHeight, 26), 200);
    input.style.height = next + 'px';
    input.style.overflowY = input.scrollHeight > 200 ? 'auto' : 'hidden';
  }

  function setInputText(value) {
    els.messageInput.value = value || '';
    autoResize();
  }

  function scrollToBottom(force) {
    if (!force && !state.autoScroll) return;
    if (force) state.autoScroll = true;
    requestAnimationFrame(function () {
      els.chatScroll.scrollTop = els.chatScroll.scrollHeight;
    });
  }

  function updateWelcome() {
    var hasMessages = state.messages.length > 0 || els.messages.children.length > 0;
    els.welcomeScreen.hidden = hasMessages;
  }

  function updateModeUI() {
    var isDoc = state.activeMode === 'document';
    var ready = readyDocuments().length;

    document.querySelectorAll('.mode-btn').forEach(function (button) {
      var active = button.getAttribute('data-mode') === state.activeMode;
      button.classList.toggle('active', active);
      button.setAttribute('aria-pressed', active ? 'true' : 'false');
      button.disabled = state.busy;
    });

    els.welcomeEyebrow.textContent = isDoc ? 'Document AI' : 'General AI';
    if (isDoc) {
      els.welcomeTitle.textContent = ready ? 'What would you like to know?' : 'Turn your PDFs into answers.';
      els.welcomeCopy.textContent = ready
        ? 'Ask across ' + ready + ' ready document' + (ready === 1 ? '' : 's') + '. Every answer cites its source pages.'
        : 'Upload one or more PDFs, wait for processing, then ask questions, summarize, compare, or generate study notes.';
    } else {
      els.welcomeTitle.textContent = 'How can I help you today?';
      els.welcomeCopy.textContent = 'Ask a question, draft something, or work through code. Your conversation is saved automatically.';
    }

    els.emptyDocDrop.hidden = !(isDoc && ready === 0 && !state.busy);
    els.welcomeDocNote.hidden = !(isDoc && ready > 0);
    els.welcomeDocNote.textContent = isDoc && ready > 0
      ? ready + ' ready document' + (ready === 1 ? '' : 's') + ' will be searched in this chat.'
      : '';

    els.topbarSub.textContent = isDoc
      ? 'Document AI · ' + ready + ' ready'
      : 'General AI';
    els.composerModeHint.innerHTML = isDoc
      ? '<i class="bi bi-file-earmark-text"></i> Document AI'
      : '<i class="bi bi-chat-dots"></i> General AI';
    els.messageInput.placeholder = isDoc ? 'Ask about your documents…' : 'Message Nira…';

    renderSuggestions(state.activeMode);
  }

  function renderSuggestions(mode) {
    if (state.lastSuggestionMode === mode && els.suggestionGrid.children.length === 4) return;
    state.lastSuggestionMode = mode;
    els.suggestionGrid.innerHTML = '';

    var general = [
      { icon: 'bi-lightbulb', title: 'Explain a concept', text: 'Make retrieval-augmented generation easy to understand.', prompt: 'Explain how retrieval-augmented generation works in simple terms.' },
      { icon: 'bi-code-slash', title: 'Work through code', text: 'Debug a Python function step by step.', prompt: 'Help me debug a Python function. Ask me for the code, then explain each debugging step.' },
      { icon: 'bi-envelope-paper', title: 'Draft a message', text: 'Write a polite follow-up email after a project update.', prompt: 'Write a polite follow-up email to a client after a project update.' },
      { icon: 'bi-signpost-split', title: 'Plan a learning path', text: 'Build a four-week plan to learn data structures.', prompt: 'Build a four-week study plan to learn data structures from scratch.' }
    ];
    var documents = [
      { icon: 'bi-journal-text', title: 'Summarize my documents', text: 'Get the main ideas and key points from every PDF.', prompt: 'Summarize my documents and list the key points.' },
      { icon: 'bi-patch-question', title: 'Generate MCQs', text: 'Create practice questions with an answer key.', prompt: 'Generate 10 multiple-choice questions (MCQs) from my documents with an answer key and page citations.' },
      { icon: 'bi-columns-gap', title: 'Compare documents', text: 'See where your PDFs agree and where they differ.', prompt: 'Compare my documents. Highlight the main similarities and differences.' },
      { icon: 'bi-journal-bookmark', title: 'Create study notes', text: 'Turn your PDFs into clean, revisable notes.', prompt: 'Create concise study notes from my documents, organized by topic.' }
    ];
    var items = mode === 'document' ? documents : general;
    items.forEach(function (item) {
      var button = document.createElement('button');
      button.type = 'button';
      button.className = 'suggestion-card';
      button.setAttribute('data-prompt', item.prompt);
      var icon = document.createElement('span');
      icon.className = 'suggestion-icon';
      icon.innerHTML = '<i class="bi ' + item.icon + '"></i>';
      var strong = document.createElement('strong');
      strong.textContent = item.title;
      var small = document.createElement('span');
      small.className = 'suggestion-text';
      small.textContent = item.text;
      button.append(icon, strong, small);
      button.addEventListener('click', function () {
        if (state.busy) return;
        if (mode === 'document' && readyDocuments().length === 0) {
          toast('Add a PDF first to chat with your documents. Opening the PDF picker…', 'info');
          var picker = document.getElementById('sidebarFileInput');
          if (picker) picker.click();
          return;
        }
        setInputText(item.prompt);
        els.messageInput.focus();
        if (!state.llm.configured) {
          toast('AI chat is not configured yet. Add LLM_API_KEY to .env and restart the server.', 'warning');
          return;
        }
        handleSend();
      });
      els.suggestionGrid.appendChild(button);
    });
  }

  function updateComposerState() {
    var configured = !!(state.llm && state.llm.configured);
    els.sendBtn.disabled = !state.busy && !configured;
    els.sendBtn.classList.toggle('is-stop', state.busy);
    els.sendBtn.setAttribute('aria-label', state.busy ? 'Stop generating' : 'Send message');
    els.sendBtn.title = state.busy ? 'Stop generating' : 'Send message';
    els.composerForm.classList.toggle('is-busy', state.busy);
    els.composerAttachBtn.disabled = state.busy;
    document.querySelectorAll('.mode-btn').forEach(function (button) { button.disabled = state.busy; });
    updateConversationChrome();
  }

  function updateConversationChrome() {
    var hasConversation = !!state.conversationId;
    els.exportBtn.disabled = !hasConversation || state.busy;
    els.clearChatBtn.disabled = !hasConversation || state.messages.length === 0 || state.busy;
    if (hasConversation) {
      els.exportMd.href = '/api/conversations/' + state.conversationId + '/export?format=md';
      els.exportTxt.href = '/api/conversations/' + state.conversationId + '/export?format=txt';
    } else {
      els.exportMd.href = '#';
      els.exportTxt.href = '#';
    }
    els.conversationTitle.textContent = (state.conversation && state.conversation.title) || 'New chat';
  }

  function updateLlmUI() {
    var configured = !!(state.llm && state.llm.configured);
    els.llmBanner.hidden = configured;
    if (els.settingsLlmStatus) {
      els.settingsLlmStatus.textContent = configured
        ? 'Connected to ' + (state.llm.provider || 'your provider') + ' · model ' + state.llm.model
        : 'Not configured. Add LLM_API_KEY to .env and restart the server.';
    }
    if (els.settingsLlmBadge) {
      els.settingsLlmBadge.textContent = configured ? 'Ready' : 'Not set';
      els.settingsLlmBadge.className = 'settings-badge ' + (configured ? 'badge-ok' : 'badge-muted');
    }
    if (els.settingsUploadLimit) {
      els.settingsUploadLimit.textContent = 'Up to ' + (bootstrap.max_upload_mb || 20) + ' MB per PDF. Scanned PDFs are read with OCR, which takes longer.';
    }
  }

  async function setMode(mode) {
    if (state.busy || (mode !== 'general' && mode !== 'document') || mode === state.activeMode) return;
    var previous = state.activeMode;
    state.activeMode = mode;
    updateModeUI();
    if (!state.conversationId) return;
    try {
      var data = await apiFetch('/api/conversations/' + state.conversationId, { method: 'PATCH', body: { mode: mode } });
      if (state.conversationId === data.conversation.id) {
        state.conversation = data.conversation;
      }
      var listed = state.conversations.find(function (item) { return item.id === data.conversation.id; });
      if (listed) listed.mode = data.conversation.mode;
      renderConversationList();
    } catch (error) {
      if (state.conversationId && state.activeMode === mode) {
        state.activeMode = previous;
        updateModeUI();
      }
      toast(error.message || 'Could not change the mode.', 'error');
    }
  }

  // ---------------------------------------------------------------------
  // Messages
  // ---------------------------------------------------------------------

  function renderSources(row, message) {
    var container = row.querySelector('.msg-sources');
    if (!container) return;
    container.innerHTML = '';
    if (message.role !== 'assistant' || !message.sources || !message.sources.length) {
      container.hidden = true;
      return;
    }
    container.hidden = false;
    var label = document.createElement('span');
    label.className = 'sources-label';
    label.innerHTML = '<i class="bi bi-journal-bookmark"></i> Sources';
    var list = document.createElement('div');
    list.className = 'source-chips';
    message.sources.forEach(function (source) {
      var link = document.createElement('a');
      link.className = 'source-chip';
      link.href = source.url || ('/api/documents/' + source.document_id + '/file/' + encodeURIComponent(source.document_name || 'document.pdf') + '#page=' + source.page);
      link.target = '_blank';
      link.rel = 'noopener';
      link.title = source.document_name + ' — page ' + source.page;
      var number = document.createElement('span');
      number.className = 'source-num';
      number.textContent = source.index;
      var name = document.createElement('span');
      name.className = 'source-name';
      name.textContent = source.document_name;
      var page = document.createElement('span');
      page.className = 'source-page';
      page.textContent = 'p. ' + source.page;
      link.append(number, name, page);
      list.appendChild(link);
    });
    container.append(label, list);
  }

  function addActionButton(actions, icon, label, action, extraClass, pressed) {
    var button = document.createElement('button');
    button.type = 'button';
    button.className = 'msg-action' + (extraClass ? ' ' + extraClass : '');
    button.setAttribute('data-action', action);
    button.setAttribute('aria-label', label);
    button.title = label;
    if (pressed !== undefined) button.setAttribute('aria-pressed', pressed ? 'true' : 'false');
    button.innerHTML = '<i class="bi ' + icon + '"></i>';
    actions.appendChild(button);
  }

  function renderMessageActions(row, message, opts) {
    opts = opts || {};
    var actions = row.querySelector('.msg-actions');
    if (!actions) return;
    actions.innerHTML = '';
    actions.hidden = false;
    if (opts.typing || opts.hideActions || state.busy) return;

    var id = String(message.id);
    if (message.role === 'user') {
      addActionButton(actions, 'bi-clipboard', 'Copy message', 'copy');
      var latestUser = getLatestUserMessage();
      if (latestUser && String(latestUser.id) === id) {
        addActionButton(actions, 'bi-pencil-square', 'Edit and regenerate', 'edit');
      }
      return;
    }

    if (message.status === 'streaming') return;
    if (message.content) addActionButton(actions, 'bi-clipboard', 'Copy answer', 'copy');

    var last = state.messages[state.messages.length - 1];
    if (last && String(last.id) === id && message.role === 'assistant') {
      addActionButton(actions, 'bi-arrow-clockwise', 'Regenerate answer', 'regenerate');
    }
    var up = message.feedback === 1;
    var down = message.feedback === -1;
    addActionButton(actions, up ? 'bi-hand-thumbs-up-fill' : 'bi-hand-thumbs-up', up ? 'Remove thumbs up' : 'Good response', 'feedback-up', 'feedback-up' + (up ? ' active' : ''), up);
    addActionButton(actions, down ? 'bi-hand-thumbs-down-fill' : 'bi-hand-thumbs-down', down ? 'Remove thumbs down' : 'Bad response', 'feedback-down', 'feedback-down' + (down ? ' active' : ''), down);
  }

  function fillMessageElement(row, message, opts) {
    opts = opts || {};
    row.dataset.messageId = message.id;
    row.dataset.role = message.role;
    if (message.temp) row.dataset.temp = 'true';
    else row.removeAttribute('data-temp');
    row.classList.remove('is-editing');

    var meta = row.querySelector('.msg-meta');
    meta.innerHTML = '';
    var author = document.createElement('strong');
    author.textContent = message.role === 'user' ? 'You' : 'Nira';
    var time = document.createElement('span');
    time.className = 'msg-time';
    time.textContent = formatTimestamp(message.created_at);
    meta.append(author, time);

    var bubble = row.querySelector('.msg-bubble');
    bubble.innerHTML = '';
    bubble.classList.toggle('is-error', message.status === 'error' && !opts.typing);
    bubble.classList.toggle('is-typing', !!(opts.typing || (message.role === 'assistant' && message.status === 'streaming' && !message.content)));

    var content = document.createElement('div');
    if (message.role === 'user') {
      content.className = 'msg-content plain-text';
      content.textContent = message.content || '';
      bubble.appendChild(content);
    } else {
      content.className = 'msg-content markdown-body';
      if (opts.typing || (message.status === 'streaming' && !message.content)) {
        content.innerHTML = typingMarkup(opts.typingLabel || 'Thinking…');
      } else if (!message.content && message.status === 'stopped') {
        var placeholder = document.createElement('p');
        placeholder.className = 'msg-placeholder';
        placeholder.textContent = 'Generation stopped.';
        content.appendChild(placeholder);
      } else if (!message.content && message.status === 'error') {
        content.hidden = true;
      } else {
        content.innerHTML = renderMarkdown(message.content || '') +
          (message.status === 'streaming' ? '<span class="stream-caret" aria-hidden="true"></span>' : '');
      }
      bubble.appendChild(content);
      if (message.status === 'error' && message.error && !opts.typing) {
        var errorBox = document.createElement('div');
        errorBox.className = 'msg-error';
        var errorIcon = document.createElement('i');
        errorIcon.className = 'bi bi-exclamation-triangle';
        var errorText = document.createElement('span');
        errorText.textContent = message.error;
        errorBox.append(errorIcon, errorText);
        bubble.appendChild(errorBox);
      }
    }

    renderSources(row, message);
    renderMessageActions(row, message, opts);
  }

  function createMessageElement(message, opts) {
    opts = opts || {};
    var isUser = message.role === 'user';
    var row = document.createElement('div');
    row.className = 'message-row ' + (isUser ? 'user-row' : 'assistant-row');

    var avatar = document.createElement('div');
    avatar.className = 'msg-avatar ' + (isUser ? 'user-avatar' : 'ai-avatar');
    avatar.setAttribute('aria-hidden', 'true');
    if (isUser) {
      avatar.textContent = state.user.initials || 'U';
    } else {
      var image = document.createElement('img');
      image.src = '/static/favicon.svg';
      image.alt = '';
      image.width = 32;
      image.height = 32;
      avatar.appendChild(image);
    }

    var column = document.createElement('div');
    column.className = 'msg-column';
    var meta = document.createElement('div');
    meta.className = 'msg-meta';
    var bubble = document.createElement('div');
    bubble.className = 'msg-bubble';
    var sources = document.createElement('div');
    sources.className = 'msg-sources';
    sources.hidden = true;
    var actions = document.createElement('div');
    actions.className = 'msg-actions';
    column.append(meta, bubble, sources, actions);

    if (isUser) row.append(column, avatar);
    else row.append(avatar, column);

    fillMessageElement(row, message, opts);
    return row;
  }

  function renderAllMessages() {
    cancelStreamFrame();
    state.streaming = null;
    els.messages.innerHTML = '';
    state.messages.forEach(function (message) {
      els.messages.appendChild(createMessageElement(message));
    });
    updateWelcome();
    if (state.autoScroll) scrollToBottom(true);
  }

  function refreshAllMessageActions() {
    els.messages.querySelectorAll('.message-row').forEach(function (row) {
      if (row.dataset.temp === 'true' || row.classList.contains('is-editing')) return;
      var message = getMessage(row.dataset.messageId);
      if (!message) return;
      renderMessageActions(row, message);
    });
  }

  function appendTempMessages(text, typingLabel) {
    var now = new Date().toISOString();
    var userMessage = { id: 'temp-user-' + state.runId, role: 'user', content: text, status: 'complete', created_at: now, temp: true };
    var assistantMessage = { id: 'temp-assistant-' + state.runId, role: 'assistant', content: '', status: 'streaming', sources: [], created_at: now, temp: true };
    var userNode = createMessageElement(userMessage, { hideActions: true });
    var assistantNode = createMessageElement(assistantMessage, { typing: true, typingLabel: typingLabel });
    els.messages.append(userNode, assistantNode);
    updateWelcome();
    scrollToBottom(true);
    return { userNode: userNode, assistantNode: assistantNode };
  }

  function cancelStreamFrame() {
    if (streamFrame) {
      cancelAnimationFrame(streamFrame);
      streamFrame = null;
    }
  }

  function updateStreamingContent(text, final) {
    var stream = state.streaming;
    if (!stream || !stream.contentEl) return;
    stream.latestText = text;
    var paint = function () {
      streamFrame = null;
      if (state.streaming !== stream) return;
      stream.contentEl.innerHTML = renderMarkdown(stream.latestText || '') + (final ? '' : '<span class="stream-caret" aria-hidden="true"></span>');
      if (state.autoScroll) scrollToBottom(false);
    };
    if (final) {
      cancelStreamFrame();
      paint();
      return;
    }
    if (streamFrame) return;
    streamFrame = requestAnimationFrame(paint);
  }

  // ---------------------------------------------------------------------
  // Modals
  // ---------------------------------------------------------------------

  function confirmAction(options) {
    options = options || {};
    return new Promise(function (resolve) {
      if (!window.bootstrap || !bootstrap.Modal || !els.confirmModal) { resolve(true); return; }
      els.confirmTitle.textContent = options.title || 'Are you sure?';
      els.confirmMessage.textContent = options.message || '';
      els.confirmOkBtn.textContent = options.confirmLabel || 'Confirm';
      els.confirmOkBtn.className = 'btn ' + (options.primary ? 'btn-primary' : 'btn-danger-soft');
      var modal = bootstrap.Modal.getOrCreateInstance(els.confirmModal);
      var settled = false;
      function finish(value) {
        if (settled) return;
        settled = true;
        els.confirmOkBtn.removeEventListener('click', onOk);
        if (value) modal.hide();
        resolve(value);
      }
      function onOk() { finish(true); }
      function onHidden() { finish(false); }
      els.confirmOkBtn.addEventListener('click', onOk);
      els.confirmModal.addEventListener('hidden.bs.modal', onHidden, { once: true });
      modal.show();
    });
  }

  // ---------------------------------------------------------------------
  // Conversations sidebar
  // ---------------------------------------------------------------------

  function renderConversationList() {
    els.conversationList.innerHTML = '';
    els.conversationCount.textContent = String(state.conversations.length);
    if (!state.conversations.length) {
      var empty = document.createElement('div');
      empty.className = 'conv-empty';
      var icon = document.createElement('i');
      icon.className = 'bi ' + (state.searchQuery ? 'bi-search' : 'bi-chat-square-dots');
      var text = document.createElement('span');
      text.textContent = state.searchQuery ? 'No chats match your search.' : 'No conversations yet. Start a new chat.';
      empty.append(icon, text);
      els.conversationList.appendChild(empty);
      return;
    }
    state.conversations.forEach(function (conversation) {
      var item = document.createElement('div');
      item.className = 'conv-item' + (conversation.id === state.conversationId ? ' active' : '');
      item.setAttribute('role', 'listitem');
      item.dataset.id = conversation.id;

      var link = document.createElement('a');
      link.className = 'conv-link';
      link.href = '/chat/' + conversation.id;
      link.dataset.conversationId = conversation.id;
      link.title = conversation.title;
      var icon = document.createElement('i');
      icon.className = 'bi ' + (conversation.mode === 'document' ? 'bi-file-earmark-text' : 'bi-chat-dots');
      var title = document.createElement('span');
      title.className = 'conv-title';
      title.textContent = conversation.title;
      var time = document.createElement('span');
      time.className = 'conv-time';
      time.textContent = relativeTime(conversation.updated_at);
      var textWrap = document.createElement('span');
      textWrap.className = 'conv-text';
      textWrap.append(title, time);
      link.append(icon, textWrap);

      var actions = document.createElement('div');
      actions.className = 'conv-actions';
      var rename = document.createElement('button');
      rename.type = 'button';
      rename.className = 'conv-action';
      rename.dataset.action = 'rename-conv';
      rename.dataset.id = conversation.id;
      rename.title = 'Rename conversation';
      rename.setAttribute('aria-label', 'Rename ' + conversation.title);
      rename.innerHTML = '<i class="bi bi-pencil"></i>';
      var remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'conv-action conv-action-danger';
      remove.dataset.action = 'delete-conv';
      remove.dataset.id = conversation.id;
      remove.title = 'Delete conversation';
      remove.setAttribute('aria-label', 'Delete ' + conversation.title);
      remove.innerHTML = '<i class="bi bi-trash3"></i>';
      actions.append(rename, remove);

      item.append(link, actions);
      els.conversationList.appendChild(item);
    });
  }

  async function loadConversations(query) {
    var requestId = ++state.conversationsRequestId;
    var q = (query || '').trim();
    try {
      var data = await apiFetch('/api/conversations' + (q ? '?q=' + encodeURIComponent(q) : ''));
      if (requestId !== state.conversationsRequestId) return;
      state.conversations = data.conversations || [];
      renderConversationList();
    } catch (error) {
      if (requestId === state.conversationsRequestId) toast(error.message || 'Could not load conversations.', 'error');
    }
  }

  function applyConversationPayload(conversation, updateUrl) {
    if (!conversation) return;
    state.conversationId = conversation.id;
    state.conversation = conversation;
    if (updateUrl) {
      var target = '/chat/' + conversation.id;
      if (window.location.pathname !== target) {
        window.history.pushState({ conversationId: conversation.id }, '', target);
      }
    }
    updateConversationChrome();
  }

  function resetToNewChatUI() {
    state.messages = [];
    els.messages.innerHTML = '';
    state.conversation = null;
    state.conversationId = null;
    els.conversationTitle.textContent = 'New chat';
    updateModeUI();
    updateWelcome();
    updateConversationChrome();
    updateComposerState();
    renderConversationList();
  }

  function closeMobileSidebar() {
    document.body.classList.remove('sidebar-open');
    if (els.sidebarOverlay) els.sidebarOverlay.classList.remove('show');
    if (els.sidebarToggleBtn) els.sidebarToggleBtn.setAttribute('aria-expanded', 'false');
  }

  function openMobileSidebar() {
    if (!mobileQuery.matches) return;
    document.body.classList.add('sidebar-open');
    if (els.sidebarOverlay) els.sidebarOverlay.classList.add('show');
    if (els.sidebarToggleBtn) els.sidebarToggleBtn.setAttribute('aria-expanded', 'true');
  }

  function toggleSidebar() {
    if (mobileQuery.matches) {
      if (document.body.classList.contains('sidebar-open')) closeMobileSidebar();
      else openMobileSidebar();
    } else {
      var collapsed = els.appShell.classList.toggle('sidebar-collapsed');
      try { window.localStorage.setItem('nira-sidebar-collapsed', collapsed ? '1' : '0'); } catch (error) { /* ignore */ }
    }
  }

  function stopCurrentRunSilently() {
    state.runId += 1;
    if (state.controller) {
      try { state.controller.abort(); } catch (error) { /* ignore */ }
    }
    state.controller = null;
    state.busy = false;
    state.streaming = null;
    cancelStreamFrame();
  }

  function startNewChat(options) {
    options = options || {};
    state.loadSeq += 1;
    stopCurrentRunSilently();
    state.messages = [];
    state.conversationId = null;
    state.conversation = null;
    state.autoScroll = true;
    if (options.mode === 'general' || options.mode === 'document') state.activeMode = options.mode;
    if (options.clearComposer !== false) {
      setInputText('');
      if (window.NiraUpload && !NiraUpload._uploading) NiraUpload.clearStaged();
    }
    els.messages.innerHTML = '';
    els.conversationTitle.textContent = 'New chat';
    updateModeUI();
    updateWelcome();
    updateConversationChrome();
    updateComposerState();
    renderConversationList();
    if (options.push !== false) window.history.pushState({}, '', '/chat');
    closeMobileSidebar();
    if (options.focus !== false) els.messageInput.focus();
  }

  async function loadConversation(id, options) {
    options = options || {};
    var loadToken = ++state.loadSeq;
    stopCurrentRunSilently();
    cancelStreamFrame();
    try {
      var data = await apiFetch('/api/conversations/' + encodeURIComponent(id));
      if (loadToken !== state.loadSeq) return;
      state.conversationId = data.conversation.id;
      state.conversation = data.conversation;
      state.messages = Array.isArray(data.messages) ? data.messages : [];
      state.activeMode = data.conversation.mode === 'document' ? 'document' : 'general';
      state.autoScroll = true;
      els.conversationTitle.textContent = data.conversation.title;
      renderAllMessages();
      updateModeUI();
      updateConversationChrome();
      updateComposerState();
      renderConversationList();
      if (options.push !== false) {
        var target = '/chat/' + state.conversationId;
        if (window.location.pathname !== target) window.history.pushState({ conversationId: state.conversationId }, '', target);
      }
      closeMobileSidebar();
    } catch (error) {
      if (loadToken !== state.loadSeq) return;
      toast(error.message || 'Could not open the conversation.', 'error');
      if (error.status === 404 || error.status === 403) {
        startNewChat({ push: true, mode: 'general', clearComposer: false, focus: false });
      } else {
        updateComposerState();
      }
    }
  }

  // ---------------------------------------------------------------------
  // Streaming
  // ---------------------------------------------------------------------

  function beginRun() {
    state.runId += 1;
    state.busy = true;
    state.controller = new AbortController();
    updateComposerState();
    return { runId: state.runId, signal: state.controller.signal };
  }

  function endRun(run) {
    if (!isCurrentRun(run)) return;
    state.busy = false;
    state.controller = null;
    state.streaming = null;
    cancelStreamFrame();
    updateComposerState();
    refreshAllMessageActions();
    loadConversations(state.searchQuery);
  }

  function handleStop() {
    if (state.controller) {
      try { state.controller.abort(); } catch (error) { /* ignore */ }
    }
  }

  async function runStreamRequest(options) {
    var url = options.url;
    var payload = options.payload || {};
    var kind = options.kind;
    var run = options.run;
    var tempNodes = options.tempNodes || null;
    var originalText = options.originalText || '';
    var oldRow = options.oldRow || null;
    var oldMessage = options.oldMessage || null;
    var typingLabel = options.typingLabel || 'Thinking…';

    var startReceived = false;
    var assistantId = null;
    var assistantEl = null;
    var accumulated = '';
    var sources = [];
    var doneReceived = false;
    var streamError = null;

    function isCurrent() { return isCurrentRun(run); }

    function rollbackBeforeStart(reason, message) {
      if (kind === 'send' && tempNodes) {
        tempNodes.userNode.remove();
        tempNodes.assistantNode.remove();
        if (!els.messageInput.value.trim() && originalText) setInputText(originalText);
      } else if (kind === 'regenerate' && oldRow && oldMessage) {
        fillMessageElement(oldRow, oldMessage);
      }
      if (reason === 'error' && message) toast(message, 'error');
      updateWelcome();
      refreshAllMessageActions();
      updateConversationChrome();
    }

    function finalizeAssistant(finalMessage, fallbackStatus, fallbackError) {
      if (!assistantId || !assistantEl) return;
      cancelStreamFrame();
      var message = getMessage(assistantId);
      if (!message) return;
      if (finalMessage && finalMessage.id !== undefined && finalMessage.id !== null) {
        var index = state.messages.findIndex(function (item) { return String(item.id) === String(assistantId); });
        if (index !== -1) state.messages[index] = finalMessage;
        message = finalMessage;
      } else {
        message.content = accumulated;
        message.sources = sources;
        message.status = fallbackStatus;
        message.error = fallbackError || null;
      }
      fillMessageElement(assistantEl, message);
      state.streaming = null;
      updateWelcome();
      if (state.autoScroll) scrollToBottom(false);
    }

    function onStart(data) {
      if (!data || !data.conversation || !data.assistant_message || !data.user_message) {
        throw new ApiError('The server sent an incomplete response. Try again.', 0, 'bad_stream');
      }
      startReceived = true;
      state.activeMode = data.mode === 'document' ? 'document' : 'general';
      applyConversationPayload(data.conversation, kind === 'send');
      var assistantMessage = data.assistant_message;
      assistantId = assistantMessage.id;

      if (kind === 'send') {
        if (tempNodes) {
          tempNodes.userNode.remove();
          tempNodes.assistantNode.remove();
        }
        state.messages.push(data.user_message, assistantMessage);
        els.messages.appendChild(createMessageElement(data.user_message));
        assistantEl = createMessageElement(assistantMessage, { typing: true, typingLabel: typingLabel });
        els.messages.appendChild(assistantEl);
      } else if (kind === 'regenerate') {
        if (oldRow) oldRow.remove();
        if (oldMessage) {
          state.messages = state.messages.filter(function (item) { return String(item.id) !== String(oldMessage.id); });
        }
        state.messages.push(assistantMessage);
        assistantEl = createMessageElement(assistantMessage, { typing: true, typingLabel: typingLabel });
        els.messages.appendChild(assistantEl);
      } else {
        var userIndex = state.messages.findIndex(function (item) { return String(item.id) === String(data.user_message.id); });
        if (userIndex !== -1) state.messages = state.messages.slice(0, userIndex);
        state.messages.push(data.user_message, assistantMessage);
        renderAllMessages();
        assistantEl = findRow(assistantId);
        if (assistantEl) fillMessageElement(assistantEl, assistantMessage, { typing: true, typingLabel: typingLabel });
      }
      if (assistantEl) {
        var bubble = assistantEl.querySelector('.msg-bubble');
        if (bubble) bubble.classList.add('is-typing');
      }
      state.streaming = {
        assistantId: assistantId,
        contentEl: assistantEl ? assistantEl.querySelector('.msg-content') : null,
        latestText: ''
      };
      updateModeUI();
      updateWelcome();
      updateConversationChrome();
      updateComposerState();
      refreshAllMessageActions();
      scrollToBottom(true);
      loadConversations(state.searchQuery);
    }

    function onSources(data) {
      sources = data && Array.isArray(data.sources) ? data.sources : [];
      var message = getMessage(assistantId);
      if (message) message.sources = sources;
      if (assistantEl) renderSources(assistantEl, { role: 'assistant', sources: sources });
      if (state.autoScroll) scrollToBottom(false);
    }

    function onToken(data) {
      if (!isCurrent() || typeof data.content !== 'string') return;
      if (!state.streaming || !assistantEl) return;
      accumulated += data.content;
      var message = getMessage(assistantId);
      if (message) message.content = accumulated;
      var bubble = assistantEl.querySelector('.msg-bubble');
      if (bubble) bubble.classList.remove('is-typing');
      updateStreamingContent(accumulated, false);
    }

    function onDone(data) {
      doneReceived = true;
      if (data && data.conversation) applyConversationPayload(data.conversation, false);
      finalizeAssistant(data && data.assistant_message, 'complete', null);
    }

    function onErrorEvent(data) {
      streamError = (data && data.error) || 'The AI service could not complete this response.';
      if (data && data.conversation) applyConversationPayload(data.conversation, false);
      var finalMessage = data && data.assistant_message && data.assistant_message.status === 'error' ? data.assistant_message : null;
      finalizeAssistant(finalMessage, 'error', streamError);
      toast(streamError, 'error');
    }

    function dispatchBlock(block, decodeEvent) {
      if (!block || !block.trim()) return;
      var eventName = 'message';
      var dataLines = [];
      block.split('\n').forEach(function (line) {
        if (line.indexOf('event:') === 0) eventName = line.slice(6).trim();
        else if (line.indexOf('data:') === 0) dataLines.push(line.slice(5).replace(/^ /, ''));
      });
      if (!dataLines.length) return;
      var data;
      try { data = JSON.parse(dataLines.join('\n')); } catch (error) { return; }
      decodeEvent(eventName, data);
    }

    try {
      var response = await fetch(url, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'Accept': 'text/event-stream',
          'X-CSRF-Token': CSRF
        },
        body: JSON.stringify(payload),
        signal: run.signal
      });

      if (!response.ok) {
        var errorData = await parseJsonSafe(response);
        if (response.status === 401) {
          toast('Your session has ended. Redirecting to sign in…', 'error');
          window.setTimeout(function () { window.location.assign('/login'); }, 1200);
        }
        throw new ApiError((errorData && errorData.error) || 'The request could not be completed.', response.status, errorData && errorData.code);
      }
      if (!response.body || typeof response.body.getReader !== 'function') {
        throw new ApiError('This browser cannot read streamed responses. Use a current browser and try again.', 0, 'no_stream');
      }

      var reader = response.body.getReader();
      var decoder = new TextDecoder();
      var buffer = '';
      var handleEvent = function (eventName, data) {
        if (eventName === 'start') onStart(data);
        else if (eventName === 'sources') onSources(data);
        else if (eventName === 'token') onToken(data);
        else if (eventName === 'done') onDone(data);
        else if (eventName === 'error') onErrorEvent(data);
      };

      for (;;) {
        var chunk = await reader.read();
        if (chunk.done) break;
        buffer += decoder.decode(chunk.value, { stream: true });
        var boundary;
        while ((boundary = buffer.indexOf('\n\n')) !== -1) {
          var block = buffer.slice(0, boundary);
          buffer = buffer.slice(boundary + 2);
          dispatchBlock(block, handleEvent);
          if (!isCurrent()) {
            try { await reader.cancel(); } catch (error) { /* ignore */ }
            return;
          }
        }
      }
      buffer += decoder.decode();
      if (buffer.trim()) dispatchBlock(buffer, handleEvent);

      if (!doneReceived && !streamError) {
        throw new ApiError('The response ended before it was complete. Try regenerating the answer.', 0, 'incomplete');
      }
    } catch (error) {
      if (!isCurrent()) return;
      var aborted = (error && error.name === 'AbortError') || run.signal.aborted;
      if (aborted) {
        if (startReceived && assistantId && assistantEl) finalizeAssistant(null, 'stopped', null);
        else rollbackBeforeStart('stopped', null);
        return;
      }
      var message = (error && error.message) || 'The response could not be completed. Try again.';
      if (startReceived && assistantId && assistantEl) {
        finalizeAssistant(null, 'error', message);
        toast(message, 'error');
      } else {
        rollbackBeforeStart('error', message);
      }
    } finally {
      if (isCurrent()) {
        state.busy = false;
        state.controller = null;
        state.streaming = null;
        cancelStreamFrame();
        updateComposerState();
        updateConversationChrome();
        refreshAllMessageActions();
        loadConversations(state.searchQuery);
      }
    }
  }

  // ---------------------------------------------------------------------
  // Send, regenerate, edit, feedback, copy
  // ---------------------------------------------------------------------

  async function handleSend() {
    if (state.busy) return;
    if (!state.llm.configured) {
      toast('AI chat is not configured yet. Add LLM_API_KEY to .env and restart the server.', 'warning');
      return;
    }
    var text = els.messageInput.value.trim();
    var staged = window.NiraUpload ? NiraUpload.getStaged() : [];
    if (!text && !staged.length) {
      els.messageInput.focus();
      return;
    }
    if (staged.length) {
      if (!text) text = 'Summarize the attached PDF documents and list the key points.';
      if (state.activeMode !== 'document') {
        state.activeMode = 'document';
        updateModeUI();
      }
    }
    var mode = state.activeMode;
    var run = beginRun();
    setInputText('');
    var initialLabel = staged.length
      ? 'Uploading and reading your PDFs…'
      : (mode === 'document' ? 'Searching your documents…' : 'Thinking…');
    var tempNodes = appendTempMessages(text, initialLabel);
    refreshAllMessageActions();

    try {
      if (staged.length) {
        var uploadResult = await NiraUpload.uploadAndWait(staged, function (docs) {
          if (!isCurrentRun(run)) return;
          var working = (docs || []).filter(function (doc) {
            return doc && ACTIVE_DOC_STATUSES.indexOf(doc.status) !== -1;
          });
          var label = 'Preparing your documents…';
          if (working.length) {
            var average = Math.round(working.reduce(function (sum, doc) { return sum + Number(doc.progress || 0); }, 0) / working.length);
            var everyEmbedding = working.every(function (doc) { return doc.status === 'embedding'; });
            var everyUploading = working.every(function (doc) { return doc.status === 'uploading'; });
            var verb = everyEmbedding ? 'Generating embeddings' : (everyUploading ? 'Uploading' : 'Processing');
            label = verb + ' · ' + working.length + ' PDF' + (working.length === 1 ? '' : 's') + ' · ' + average + '%';
          } else {
            label = 'Reading your documents…';
          }
          var labelNode = tempNodes.assistantNode.querySelector('.typing-label');
          if (labelNode) labelNode.textContent = label;
        }, run.signal);

        if (!isCurrentRun(run)) return;
        if (!uploadResult.completed.length) {
          throw new ApiError('None of the attached PDFs finished processing successfully. Check the document errors and try again.', 422, 'no_ready_documents');
        }
        NiraUpload.clearStaged();
        updateModeUI();
      }
    } catch (error) {
      if (!isCurrentRun(run)) return;
      tempNodes.userNode.remove();
      tempNodes.assistantNode.remove();
      if (!els.messageInput.value.trim()) setInputText(text);
      if (!(error && error.name === 'AbortError')) {
        toast((error && error.message) || 'The message could not be sent.', 'error');
      }
      updateWelcome();
      endRun(run);
      return;
    }

    if (!isCurrentRun(run)) return;
    var finalTypingLabel = mode === 'document' ? 'Searching your documents…' : 'Thinking…';
    var finalLabelNode = tempNodes.assistantNode.querySelector('.typing-label');
    if (finalLabelNode) finalLabelNode.textContent = finalTypingLabel;
    await runStreamRequest({
      url: '/api/chat/stream',
      payload: { message: text, mode: mode, conversation_id: state.conversationId },
      kind: 'send',
      run: run,
      tempNodes: tempNodes,
      originalText: text,
      typingLabel: finalTypingLabel
    });
  }

  function regenerateMessage(messageId) {
    if (state.busy) return;
    if (!state.llm.configured) {
      toast('AI chat is not configured yet. Add LLM_API_KEY to .env and restart the server.', 'warning');
      return;
    }
    var message = getMessage(messageId);
    if (!message || message.role !== 'assistant') return;
    var row = findRow(messageId);
    if (!row) return;
    var typingLabel = state.activeMode === 'document' ? 'Searching your documents…' : 'Thinking…';
    var run = beginRun();
    refreshAllMessageActions();
    fillMessageElement(row, Object.assign({}, message, { content: '', status: 'streaming', sources: [] }), { typing: true, typingLabel: typingLabel });
    runStreamRequest({
      url: '/api/messages/' + encodeURIComponent(messageId) + '/regenerate',
      payload: {},
      kind: 'regenerate',
      run: run,
      oldRow: row,
      oldMessage: message,
      typingLabel: typingLabel
    });
  }

  async function handleCopy(messageId) {
    var message = getMessage(messageId);
    if (!message) return;
    var ok = await copyText(message.content || '');
    toast(ok ? 'Copied to clipboard.' : 'Could not copy automatically. Select the text and copy it.', ok ? 'success' : 'error');
  }

  async function handleFeedback(messageId, value) {
    if (state.busy) return;
    var message = getMessage(messageId);
    if (!message || message.role !== 'assistant') return;
    var previous = message.feedback === undefined ? null : message.feedback;
    var next = previous === value ? 0 : value;
    message.feedback = next === 0 ? null : next;
    refreshAllMessageActions();
    try {
      var data = await apiFetch('/api/messages/' + encodeURIComponent(messageId) + '/feedback', {
        method: 'POST',
        body: { feedback: next }
      });
      message.feedback = data.message.feedback;
      refreshAllMessageActions();
    } catch (error) {
      message.feedback = previous;
      refreshAllMessageActions();
      toast(error.message || 'Could not save your feedback.', 'error');
    }
  }

  function growTextarea(textarea, maxHeight) {
    textarea.style.height = 'auto';
    textarea.style.height = Math.min(Math.max(textarea.scrollHeight, 44), maxHeight) + 'px';
    textarea.style.overflowY = textarea.scrollHeight > maxHeight ? 'auto' : 'hidden';
  }

  function cancelEdit(row, message) {
    row.classList.remove('is-editing');
    fillMessageElement(row, message);
    refreshAllMessageActions();
  }

  function startEdit(messageId) {
    if (state.busy) return;
    var message = getMessage(messageId);
    if (!message || message.role !== 'user') return;
    var latestUser = getLatestUserMessage();
    if (!latestUser || String(latestUser.id) !== String(message.id)) {
      toast('Only your latest question can be edited.', 'info');
      return;
    }
    var row = findRow(messageId);
    if (!row || row.classList.contains('is-editing')) return;

    row.classList.add('is-editing');
    var bubble = row.querySelector('.msg-bubble');
    var actions = row.querySelector('.msg-actions');
    actions.hidden = true;

    var editor = document.createElement('div');
    editor.className = 'edit-box';
    var textarea = document.createElement('textarea');
    textarea.className = 'edit-textarea';
    textarea.value = message.content || '';
    textarea.maxLength = MAX_MESSAGE_CHARS;
    textarea.setAttribute('aria-label', 'Edit your message');
    growTextarea(textarea, 220);

    var bar = document.createElement('div');
    bar.className = 'edit-actions';
    var hint = document.createElement('span');
    hint.className = 'edit-hint';
    hint.textContent = 'Saving replaces this question and the answer below it.';
    var cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'btn btn-soft btn-sm';
    cancel.textContent = 'Cancel';
    var save = document.createElement('button');
    save.type = 'button';
    save.className = 'btn btn-primary btn-sm';
    save.innerHTML = '<i class="bi bi-arrow-repeat"></i> Save &amp; regenerate';
    bar.append(hint, cancel, save);
    editor.append(textarea, bar);
    bubble.replaceChildren(editor);

    function submit() {
      var newText = textarea.value.trim();
      if (!newText) {
        toast('Message cannot be empty.', 'info');
        textarea.focus();
        return;
      }
      if (newText === (message.content || '').trim()) {
        cancelEdit(row, message);
        return;
      }
      if (!state.llm.configured) {
        toast('AI chat is not configured yet. Add LLM_API_KEY to .env and restart the server.', 'warning');
        return;
      }
      if (state.busy) return;
      row.classList.remove('is-editing');
      fillMessageElement(row, message);
      var run = beginRun();
      refreshAllMessageActions();
      var typingLabel = state.activeMode === 'document' ? 'Searching your documents…' : 'Thinking…';
      runStreamRequest({
        url: '/api/messages/' + encodeURIComponent(message.id) + '/edit',
        payload: { content: newText },
        kind: 'edit',
        run: run,
        typingLabel: typingLabel
      });
    }

    cancel.addEventListener('click', function () { cancelEdit(row, message); });
    save.addEventListener('click', submit);
    textarea.addEventListener('input', function () { growTextarea(textarea, 220); });
    textarea.addEventListener('keydown', function (event) {
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        submit();
      } else if (event.key === 'Escape') {
        event.preventDefault();
        cancelEdit(row, message);
      }
    });
    textarea.focus();
    textarea.setSelectionRange(textarea.value.length, textarea.value.length);
  }

  // ---------------------------------------------------------------------
  // Conversation actions: rename, delete, clear, search, new chat
  // ---------------------------------------------------------------------

  function openRenameModal(conversationId) {
    var conversation = state.conversations.find(function (item) { return item.id === conversationId; });
    if (!conversation) return;
    state.renameTargetId = conversationId;
    els.renameInput.value = conversation.title;
    if (!window.bootstrap || !bootstrap.Modal) return;
    var modal = bootstrap.Modal.getOrCreateInstance(els.renameModal);
    modal.show();
    els.renameModal.addEventListener('shown.bs.modal', function onShown() {
      els.renameInput.focus();
      els.renameInput.select();
      els.renameModal.removeEventListener('shown.bs.modal', onShown);
    });
  }

  async function submitRename(event) {
    event.preventDefault();
    var id = state.renameTargetId;
    var title = els.renameInput.value.trim();
    if (!id) return;
    if (!title) {
      toast('Title cannot be empty.', 'info');
      els.renameInput.focus();
      return;
    }
    els.renameSaveBtn.disabled = true;
    try {
      var data = await apiFetch('/api/conversations/' + id, { method: 'PATCH', body: { title: title } });
      var modal = window.bootstrap && bootstrap.Modal ? bootstrap.Modal.getInstance(els.renameModal) : null;
      if (modal) modal.hide();
      state.conversations.forEach(function (item) {
        if (item.id === id) item.title = data.conversation.title;
      });
      if (state.conversationId === id) {
        state.conversation = Object.assign({}, state.conversation || {}, data.conversation);
        updateConversationChrome();
      }
      renderConversationList();
      toast('Conversation renamed.', 'success');
    } catch (error) {
      toast(error.message || 'Could not rename the conversation.', 'error');
    } finally {
      els.renameSaveBtn.disabled = false;
    }
  }

  async function deleteConversation(conversationId) {
    var conversation = state.conversations.find(function (item) { return item.id === conversationId; }) ||
      (state.conversation && state.conversation.id === conversationId ? state.conversation : null);
    var name = conversation ? conversation.title : 'this conversation';
    var confirmed = await confirmAction({
      title: 'Delete conversation?',
      message: '"' + name + '" and all of its messages will be permanently deleted. This cannot be undone.',
      confirmLabel: 'Delete chat'
    });
    if (!confirmed) return;
    try {
      if (state.conversationId === conversationId) handleStop();
      await apiFetch('/api/conversations/' + conversationId, { method: 'DELETE' });
      state.conversations = state.conversations.filter(function (item) { return item.id !== conversationId; });
      if (state.conversationId === conversationId) {
        startNewChat({ push: true, mode: 'general', clearComposer: false, focus: false });
      } else {
        renderConversationList();
      }
      toast('Conversation deleted.', 'success');
      loadConversations(state.searchQuery);
    } catch (error) {
      toast(error.message || 'Could not delete the conversation.', 'error');
    }
  }

  async function clearConversation() {
    if (!state.conversationId || state.busy) return;
    var confirmed = await confirmAction({
      title: 'Clear this conversation?',
      message: 'All messages in this conversation will be removed. The chat stays in your history with the same title.',
      confirmLabel: 'Clear messages'
    });
    if (!confirmed) return;
    var id = state.conversationId;
    try {
      var data = await apiFetch('/api/conversations/' + id + '/clear', { method: 'POST', body: {} });
      if (state.conversationId !== id) return;
      state.messages = [];
      state.conversation = data.conversation;
      state.autoScroll = true;
      els.messages.innerHTML = '';
      updateWelcome();
      updateConversationChrome();
      updateComposerState();
      loadConversations(state.searchQuery);
      toast('Conversation cleared.', 'success');
      els.messageInput.focus();
    } catch (error) {
      toast(error.message || 'Could not clear the conversation.', 'error');
    }
  }

  // ---------------------------------------------------------------------
  // Event wiring
  // ---------------------------------------------------------------------

  function bindEvents() {
    els.newChatBtn.addEventListener('click', function () {
      if (state.busy) handleStop();
      startNewChat({ mode: state.activeMode, clearComposer: true });
    });

    els.sidebarToggleBtn.addEventListener('click', toggleSidebar);
    if (els.sidebarCloseBtn) els.sidebarCloseBtn.addEventListener('click', closeMobileSidebar);
    if (els.sidebarOverlay) els.sidebarOverlay.addEventListener('click', closeMobileSidebar);
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape' && mobileQuery.matches && document.body.classList.contains('sidebar-open')) closeMobileSidebar();
    });

    els.conversationSearch.addEventListener('input', function () {
      state.searchQuery = els.conversationSearch.value.trim();
      window.clearTimeout(state.searchTimer);
      state.searchTimer = window.setTimeout(function () { loadConversations(state.searchQuery); }, 250);
    });

    els.conversationList.addEventListener('click', function (event) {
      var actionButton = event.target.closest('.conv-action');
      if (actionButton) {
        event.preventDefault();
        event.stopPropagation();
        var actionId = Number(actionButton.getAttribute('data-id'));
        if (actionButton.getAttribute('data-action') === 'rename-conv') openRenameModal(actionId);
        else if (actionButton.getAttribute('data-action') === 'delete-conv') deleteConversation(actionId);
        return;
      }
      var link = event.target.closest('a.conv-link');
      if (!link) return;
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
      event.preventDefault();
      var id = Number(link.getAttribute('data-conversation-id'));
      if (id && id !== state.conversationId) loadConversation(id, { push: true });
      else closeMobileSidebar();
    });

    document.querySelectorAll('.mode-btn').forEach(function (button) {
      button.addEventListener('click', function () {
        setMode(button.getAttribute('data-mode'));
        els.messageInput.focus();
      });
    });

    els.composerForm.addEventListener('submit', function (event) {
      event.preventDefault();
      if (state.busy) handleStop();
      else handleSend();
    });

    els.messageInput.addEventListener('keydown', function (event) {
      if (event.key === 'Enter' && !event.shiftKey) {
        if (event.isComposing || event.keyCode === 229) return;
        event.preventDefault();
        if (state.busy) return;
        handleSend();
      }
    });
    els.messageInput.addEventListener('input', autoResize);

    els.chatScroll.addEventListener('scroll', function () {
      var distance = els.chatScroll.scrollHeight - els.chatScroll.scrollTop - els.chatScroll.clientHeight;
      state.autoScroll = distance < 140;
    }, { passive: true });

    els.messages.addEventListener('click', function (event) {
      var codeButton = event.target.closest('[data-code-copy]');
      if (codeButton) {
        var pre = codeButton.closest('.code-block');
        var code = pre ? pre.querySelector('pre code') : null;
        if (!code) return;
        copyText(code.textContent || '').then(function (ok) {
          var label = codeButton.querySelector('span');
          var icon = codeButton.querySelector('i');
          if (ok) {
            if (label) label.textContent = 'Copied!';
            if (icon) icon.className = 'bi bi-check2';
            window.setTimeout(function () {
              if (label) label.textContent = 'Copy';
              if (icon) icon.className = 'bi bi-clipboard';
            }, 1800);
          } else {
            toast('Could not copy the code. Select it and copy manually.', 'error');
          }
        });
        return;
      }
      var actionButton = event.target.closest('.msg-action');
      if (!actionButton) return;
      var row = actionButton.closest('.message-row');
      if (!row || row.dataset.temp === 'true') return;
      var id = row.dataset.messageId;
      var action = actionButton.getAttribute('data-action');
      if (action === 'copy') handleCopy(id);
      else if (action === 'edit') startEdit(id);
      else if (action === 'regenerate') regenerateMessage(id);
      else if (action === 'feedback-up') handleFeedback(id, 1);
      else if (action === 'feedback-down') handleFeedback(id, -1);
    });

    els.renameForm.addEventListener('submit', submitRename);
    els.clearChatBtn.addEventListener('click', clearConversation);
    els.exportBtn.addEventListener('click', function (event) {
      if (!state.conversationId) event.preventDefault();
    });

    window.addEventListener('popstate', function () {
      var match = window.location.pathname.match(/^\/chat\/(\d+)$/);
      if (match) {
        loadConversation(Number(match[1]), { push: false });
      } else {
        startNewChat({ push: false, mode: state.activeMode, clearComposer: false, focus: false });
      }
    });

    if (mobileQuery && typeof mobileQuery.addEventListener === 'function') {
      mobileQuery.addEventListener('change', function () {
        if (!mobileQuery.matches) closeMobileSidebar();
      });
    }
  }

  function initUploader() {
    if (!window.NiraUpload) return;
    NiraUpload.init({
      maxBytes: Number(bootstrap.max_upload_bytes) || 20 * 1024 * 1024,
      maxMb: Number(bootstrap.max_upload_mb) || 20,
      onToast: toast,
      onChange: function () {
        updateModeUI();
      },
      onStagedChange: function (staged) {
        if (staged.length && state.activeMode !== 'document' && !state.busy) {
          setMode('document');
        }
        updateModeUI();
        updateComposerState();
      },
      confirmDelete: function (doc) {
        return confirmAction({
          title: 'Remove this PDF?',
          message: '"' + doc.original_name + '" and its search index will be deleted from your workspace. Past answers keep their text, but links to this PDF will stop working.',
          confirmLabel: 'Remove PDF'
        });
      }
    });
  }

  async function init() {
    if (!bootstrapNode) return;

    try {
      var collapsed = window.localStorage.getItem('nira-sidebar-collapsed') === '1';
      if (collapsed && !mobileQuery.matches) els.appShell.classList.add('sidebar-collapsed');
    } catch (error) { /* storage may be disabled */ }

    bindEvents();
    updateLlmUI();

    var params = new URLSearchParams(window.location.search);
    var requestedMode = params.get('mode') === 'document' ? 'document' : 'general';
    if (window.location.search) {
      window.history.replaceState({}, '', bootstrap.conversation_id ? '/chat/' + bootstrap.conversation_id : '/chat');
    }

    initUploader();

    if (bootstrap.conversation_id) {
      await loadConversation(bootstrap.conversation_id, { push: false });
    } else {
      state.activeMode = requestedMode;
      resetToNewChatUI();
    }
    await loadConversations('');
    updateModeUI();
    updateComposerState();
    updateWelcome();
    if (!mobileQuery.matches) els.messageInput.focus();
  }

  // Expose a small debugging surface without leaking secrets.
  window.NiraChat = {
    getState: function () {
      return {
        conversationId: state.conversationId,
        activeMode: state.activeMode,
        busy: state.busy,
        messageCount: state.messages.length
      };
    }
  };

  init();
})();
