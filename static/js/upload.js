/* Nira PDF uploads: staging, immediate upload, progress polling, and document list. */
(function () {
  'use strict';

  var ACTIVE = ['uploading', 'processing', 'embedding'];
  var STATUS_ICON = 'bi-file-earmark-pdf';

  function wait(ms, signal) {
    return new Promise(function (resolve, reject) {
      if (signal && signal.aborted) {
        reject(new DOMException('Aborted', 'AbortError'));
        return;
      }
      var timer = setTimeout(function () {
        cleanup();
        resolve();
      }, ms);
      function onAbort() {
        clearTimeout(timer);
        cleanup();
        reject(new DOMException('Aborted', 'AbortError'));
      }
      function cleanup() {
        if (signal) signal.removeEventListener('abort', onAbort);
      }
      if (signal) signal.addEventListener('abort', onAbort, { once: true });
    });
  }

  function formatBytes(bytes) {
    var value = Number(bytes) || 0;
    if (value < 1024) return value + ' B';
    if (value < 1024 * 1024) return (value / 1024).toFixed(value < 10240 ? 1 : 0) + ' KB';
    return (value / (1024 * 1024)).toFixed(1) + ' MB';
  }

  function clampPercent(value) {
    var number = Number(value) || 0;
    return Math.max(0, Math.min(100, Math.round(number)));
  }

  var NiraUpload = {
    csrf: '',
    maxBytes: 20 * 1024 * 1024,
    maxMb: 20,
    documents: [],
    staged: [],
    onChange: null,
    onStagedChange: null,
    onToast: null,
    confirmDelete: null,
    _seq: 0,
    _pollTimer: null,
    _polling: false,
    _uploading: false,
    _bound: false,
    _dragDepth: 0,

    init: function (options) {
      var self = this;
      options = options || {};
      Object.keys(options).forEach(function (key) { self[key] = options[key]; });
      var meta = document.querySelector('meta[name="csrf-token"]');
      this.csrf = meta ? meta.getAttribute('content') : '';
      if (!this._bound) {
        this._bound = true;
        this._bind();
      }
      this.renderStaged();
      this.refreshDocuments().catch(function (error) {
        self._toast(error.message || 'Could not load documents.', 'error');
      });
    },

    _toast: function (message, type) {
      if (typeof this.onToast === 'function') this.onToast(message, type || 'info');
    },

    _hasFiles: function (event) {
      var dt = event.dataTransfer;
      if (!dt || !dt.types) return false;
      for (var i = 0; i < dt.types.length; i += 1) {
        if (dt.types[i] === 'Files') return true;
      }
      return false;
    },

    _bind: function () {
      var self = this;
      var sidebarInput = document.getElementById('sidebarFileInput');
      var composerInput = document.getElementById('composerFileInput');
      var sidebarBtn = document.getElementById('sidebarUploadBtn');
      var attachBtn = document.getElementById('composerAttachBtn');
      var emptyChoose = document.getElementById('emptyDocChooseBtn');
      var chips = document.getElementById('attachmentChips');
      var overlay = document.getElementById('dropOverlay');

      function openSidebarPicker() { if (sidebarInput) sidebarInput.click(); }
      if (sidebarBtn) sidebarBtn.addEventListener('click', openSidebarPicker);
      if (emptyChoose) emptyChoose.addEventListener('click', openSidebarPicker);
      if (sidebarInput) {
        sidebarInput.addEventListener('change', function () {
          var files = Array.prototype.slice.call(sidebarInput.files || []);
          sidebarInput.value = '';
          if (files.length) self.handleImmediate(files);
        });
      }

      if (attachBtn) {
        attachBtn.addEventListener('click', function () {
          if (self._uploading) return;
          if (composerInput) composerInput.click();
        });
      }
      if (composerInput) {
        composerInput.addEventListener('change', function () {
          var files = Array.prototype.slice.call(composerInput.files || []);
          composerInput.value = '';
          if (files.length) self.stageFiles(files);
        });
      }
      if (chips) {
        chips.addEventListener('click', function (event) {
          var button = event.target.closest('.attach-remove');
          if (!button || self._uploading) return;
          self.removeStaged(button.getAttribute('data-key'));
        });
      }

      // Immediate-drop zones: sidebar document list and the welcome upload box.
      document.querySelectorAll('[data-immediate-drop]').forEach(function (zone) {
        zone.addEventListener('dragenter', function (event) {
          if (!self._hasFiles(event)) return;
          event.preventDefault();
          zone.classList.add('is-dragover');
        });
        zone.addEventListener('dragover', function (event) {
          if (!self._hasFiles(event)) return;
          event.preventDefault();
          if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy';
          zone.classList.add('is-dragover');
        });
        zone.addEventListener('dragleave', function (event) {
          if (!zone.contains(event.relatedTarget)) zone.classList.remove('is-dragover');
        });
        zone.addEventListener('drop', function (event) {
          if (!self._hasFiles(event)) return;
          event.preventDefault();
          event.stopPropagation();
          zone.classList.remove('is-dragover');
          self._dragDepth = 0;
          if (overlay) overlay.hidden = true;
          var files = Array.prototype.slice.call(event.dataTransfer.files || []);
          if (files.length) self.handleImmediate(files);
        });
      });

      // Global drag overlay: drops anywhere else stage attachments for the next message.
      window.addEventListener('dragenter', function (event) {
        if (!self._hasFiles(event) || !document.getElementById('composerForm')) return;
        event.preventDefault();
        self._dragDepth += 1;
        if (overlay) overlay.hidden = false;
      });
      window.addEventListener('dragover', function (event) {
        if (!self._hasFiles(event) || !document.getElementById('composerForm')) return;
        event.preventDefault();
        if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy';
      });
      window.addEventListener('dragleave', function (event) {
        if (!self._hasFiles(event) || !document.getElementById('composerForm')) return;
        self._dragDepth = Math.max(0, self._dragDepth - 1);
        if (self._dragDepth === 0 && overlay) overlay.hidden = true;
      });
      window.addEventListener('drop', function (event) {
        if (!self._hasFiles(event) || !document.getElementById('composerForm')) return;
        event.preventDefault();
        self._dragDepth = 0;
        if (overlay) overlay.hidden = true;
        var files = Array.prototype.slice.call(event.dataTransfer.files || []);
        if (files.length) self.stageFiles(files);
      });
    },

    validateFiles: function (files) {
      var valid = [];
      var errors = [];
      var self = this;
      files.forEach(function (file) {
        var name = file.name || 'Unnamed file';
        if (!/\.pdf$/i.test(name)) {
          errors.push(name + ': only PDF files are allowed.');
          return;
        }
        if (!file.size) {
          errors.push(name + ': the file is empty.');
          return;
        }
        if (file.size > self.maxBytes) {
          errors.push(name + ': the file is larger than the ' + self.maxMb + ' MB limit.');
          return;
        }
        valid.push(file);
      });
      return { valid: valid, errors: errors };
    },

    stageFiles: function (files) {
      var self = this;
      var checked = this.validateFiles(files);
      checked.errors.forEach(function (error) { self._toast(error, 'error'); });
      var added = 0;
      checked.valid.forEach(function (file) {
        var duplicate = self.staged.some(function (item) {
          return item.name === file.name && item.size === file.size && item.file.lastModified === file.lastModified;
        });
        if (duplicate) {
          self._toast(file.name + ' is already attached.', 'info');
          return;
        }
        self._seq += 1;
        self.staged.push({
          key: 'staged-' + self._seq,
          file: file,
          name: file.name,
          size: file.size,
          status: 'staged',
          progress: 0,
          docId: null,
          error: null
        });
        added += 1;
      });
      if (added) this._emitStaged();
    },

    removeStaged: function (key) {
      if (this._uploading) return;
      this.staged = this.staged.filter(function (item) { return item.key !== key; });
      this._emitStaged();
    },

    clearStaged: function () {
      if (this._uploading) return;
      this.staged = [];
      this._emitStaged();
    },

    getStaged: function () {
      return this.staged.slice();
    },

    _emitStaged: function () {
      this.renderStaged();
      if (typeof this.onStagedChange === 'function') this.onStagedChange(this.staged.slice());
    },

    renderStaged: function () {
      var self = this;
      var container = document.getElementById('attachmentChips');
      if (!container) return;
      container.innerHTML = '';
      if (!this.staged.length) {
        container.hidden = true;
        return;
      }
      container.hidden = false;
      this.staged.forEach(function (item) {
        var chip = document.createElement('div');
        chip.className = 'attach-chip status-' + item.status;
        chip.setAttribute('data-key', item.key);

        var icon = document.createElement('i');
        icon.className = 'bi ' + STATUS_ICON;
        chip.appendChild(icon);

        var main = document.createElement('div');
        main.className = 'attach-chip-main';
        var name = document.createElement('span');
        name.className = 'attach-chip-name';
        name.textContent = item.name;
        name.title = item.name;
        main.appendChild(name);

        var statusText = 'Ready to upload · ' + formatBytes(item.size);
        if (item.status === 'uploading') statusText = 'Uploading…';
        else if (ACTIVE.indexOf(item.status) !== -1) statusText = (item.status === 'uploading' ? 'Uploading' : (item.status === 'processing' ? 'Processing' : 'Generating embeddings')) + ' ' + clampPercent(item.progress) + '%';
        else if (item.status === 'completed') statusText = 'Ready · ' + formatBytes(item.size);
        else if (item.status === 'failed') statusText = item.error || 'Upload failed';

        var status = document.createElement('small');
        status.className = 'attach-chip-status';
        status.textContent = statusText;
        status.title = statusText;
        main.appendChild(status);

        if (item.status === 'uploading' || (item.status === 'staged' && self._uploading)) {
          var progress = document.createElement('div');
          progress.className = 'attach-progress';
          var bar = document.createElement('span');
          bar.style.width = clampPercent(item.status === 'uploading' ? 8 : 0) + '%';
          progress.appendChild(bar);
          main.appendChild(progress);
        } else if (ACTIVE.indexOf(item.status) !== -1) {
          var progress2 = document.createElement('div');
          progress2.className = 'attach-progress';
          var bar2 = document.createElement('span');
          bar2.style.width = clampPercent(item.progress) + '%';
          progress2.appendChild(bar2);
          main.appendChild(progress2);
        }

        chip.appendChild(main);

        var remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'attach-remove';
        remove.setAttribute('data-key', item.key);
        remove.setAttribute('aria-label', 'Remove ' + item.name);
        remove.title = self._uploading ? 'Wait for the upload to finish' : 'Remove attachment';
        remove.disabled = self._uploading;
        remove.innerHTML = '<i class="bi bi-x-lg"></i>';
        chip.appendChild(remove);
        container.appendChild(chip);
      });
    },

    _uploadFiles: async function (files, signal) {
      var form = new FormData();
      files.forEach(function (file) { form.append('files', file, file.name); });
      var response;
      try {
        response = await fetch('/api/documents', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'X-CSRF-Token': this.csrf, 'Accept': 'application/json' },
          body: form,
          signal: signal || undefined
        });
      } catch (error) {
        if (error && error.name === 'AbortError') throw error;
        throw new Error('Could not reach the server. Check your connection and try again.');
      }
      var data = null;
      try { data = await response.json(); } catch (error) { data = null; }
      if (!response.ok) {
        throw new Error((data && data.error) || 'The PDF upload failed. Try again.');
      }
      return data || { documents: [], errors: [] };
    },

    handleImmediate: async function (files) {
      var self = this;
      var checked = this.validateFiles(files);
      checked.errors.forEach(function (error) { self._toast(error, 'error'); });
      if (!checked.valid.length) return;
      try {
        var result = await this._uploadFiles(checked.valid);
        (result.documents || []).forEach(function (doc) {
          self._toast('Uploaded "' + doc.original_name + '". Processing has started.', 'success');
        });
        (result.errors || []).forEach(function (item) {
          self._toast(item.name + ': ' + item.error, 'error');
        });
        await this.refreshDocuments();
      } catch (error) {
        this._toast(error.message || 'The PDF upload failed.', 'error');
      }
    },

    uploadAndWait: async function (files, onProgress, signal) {
      var self = this;
      files = (files || []).slice();
      if (!files.length) return { documents: [], completed: [], errors: [] };
      if (this._uploading) throw new Error('Another upload is already in progress.');
      if (signal && signal.aborted) throw new DOMException('Aborted', 'AbortError');
      this._uploading = true;

      try {
        var pending = files.filter(function (item) { return !item.docId; });
        var uploadErrors = [];
        if (pending.length) {
          pending.forEach(function (item) {
            item.status = 'uploading';
            item.progress = 8;
            item.error = null;
          });
          this._emitStaged();
          var result = await this._uploadFiles(pending.map(function (item) { return item.file; }), signal);
          if (signal && signal.aborted) throw new DOMException('Aborted', 'AbortError');
          uploadErrors = result.errors || [];
          var remaining = (result.documents || []).slice();

          pending.forEach(function (item) {
            var index = remaining.findIndex(function (doc) { return doc.original_name === item.name; });
            if (index !== -1) {
              var doc = remaining.splice(index, 1)[0];
              item.docId = doc.id;
              item.status = doc.status;
              item.progress = doc.progress;
            } else {
              var matchingError = uploadErrors.find(function (err) { return err.name === item.name; });
              item.status = 'failed';
              item.error = (matchingError && matchingError.error) || 'The server did not accept this file.';
            }
          });
          uploadErrors.forEach(function (err) {
            var alreadyShown = pending.some(function (item) { return item.name === err.name; });
            if (!alreadyShown) self._toast(err.name + ': ' + err.error, 'error');
          });
          this._emitStaged();
        }

        var docIds = files.map(function (item) { return item.docId; }).filter(function (id) { return id !== null && id !== undefined; });
        if (!docIds.length) {
          throw new Error(uploadErrors.length ? uploadErrors[0].error : 'None of the attached PDFs could be uploaded.');
        }

        var deadline = Date.now() + 5 * 60 * 1000;
        var latest = [];
        for (;;) {
          if (signal && signal.aborted) throw new DOMException('Aborted', 'AbortError');
          var docs = await this.refreshDocuments();
          if (signal && signal.aborted) throw new DOMException('Aborted', 'AbortError');
          latest = docs.filter(function (doc) { return docIds.indexOf(doc.id) !== -1; });
          var anyActive = false;
          files.forEach(function (item) {
            if (!item.docId) return;
            var doc = docs.find(function (d) { return d.id === item.docId; });
            if (!doc) return;
            item.status = doc.status;
            item.progress = doc.progress;
            item.error = doc.error || null;
            if (ACTIVE.indexOf(doc.status) !== -1) anyActive = true;
          });
          this._emitStaged();
          if (typeof onProgress === 'function') onProgress(latest);
          if (!anyActive) break;
          if (Date.now() > deadline) {
            throw new Error('PDF processing is taking longer than expected. Check the Documents list in a moment.');
          }
          await wait(750, signal);
        }

        var completed = latest.filter(function (doc) { return doc.status === 'completed'; });
        var failed = latest.filter(function (doc) { return doc.status === 'failed'; });
        failed.forEach(function (doc) {
          if (doc.error) self._toast(doc.original_name + ': ' + doc.error, 'error');
        });
        return {
          documents: latest,
          completed: completed,
          errors: uploadErrors.concat(failed.map(function (doc) { return { name: doc.original_name, error: doc.error || 'Processing failed.' }; }))
        };
      } catch (error) {
        if (error && error.name === 'AbortError') {
          files.forEach(function (item) {
            if (!item.docId) {
              item.status = 'staged';
              item.progress = 0;
              item.error = null;
            }
          });
        } else {
          files.forEach(function (item) {
            if (!item.docId || ACTIVE.indexOf(item.status) !== -1) {
              item.status = 'failed';
              item.error = error.message || 'Upload failed.';
            }
          });
        }
        throw error;
      } finally {
        this._uploading = false;
        this.renderDocuments();
        this._emitStaged();
        this._ensurePolling();
      }
    },

    refreshDocuments: async function () {
      var response;
      try {
        response = await fetch('/api/documents', {
          credentials: 'same-origin',
          headers: { 'Accept': 'application/json' }
        });
      } catch (error) {
        throw new Error('Could not load your documents. Check your connection.');
      }
      if (response.status === 401) throw new Error('Your session has ended. Sign in again.');
      if (!response.ok) throw new Error('Could not load your documents.');
      var data = await response.json();
      var docs = data.documents || [];
      this.setDocuments(docs);
      return docs;
    },

    setDocuments: function (docs) {
      this.documents = Array.isArray(docs) ? docs : [];
      this.renderDocuments();
      this._syncStagedWithDocuments();
      if (typeof this.onChange === 'function') this.onChange(this.documents.slice());
      this._ensurePolling();
    },

    _syncStagedWithDocuments: function () {
      var self = this;
      if (!this.staged.length) return;
      var changed = false;
      this.staged.forEach(function (item) {
        if (!item.docId) return;
        var doc = self.documents.find(function (d) { return d.id === item.docId; });
        if (!doc) return;
        if (item.status !== doc.status || item.progress !== doc.progress || item.error !== doc.error) {
          changed = true;
          item.status = doc.status;
          item.progress = doc.progress;
          item.error = doc.error || null;
        }
      });
      if (changed) this._emitStaged();
    },

    _ensurePolling: function () {
      var self = this;
      var active = this.documents.some(function (doc) { return ACTIVE.indexOf(doc.status) !== -1; });
      if (active && !this._pollTimer) {
        this._pollTimer = window.setInterval(function () { self._pollOnce(); }, 1000);
      } else if (!active && this._pollTimer) {
        window.clearInterval(this._pollTimer);
        this._pollTimer = null;
      }
    },

    _pollOnce: async function () {
      if (this._polling) return;
      this._polling = true;
      try {
        await this.refreshDocuments();
      } catch (error) {
        /* Transient polling errors are retried on the next tick. */
      } finally {
        this._polling = false;
      }
    },

    renderDocuments: function () {
      var self = this;
      var list = document.getElementById('documentList');
      var empty = document.getElementById('docEmpty');
      var count = document.getElementById('documentCount');
      if (!list) return;
      if (count) count.textContent = String(this.documents.length);
      if (empty) empty.hidden = this.documents.length > 0;
      list.innerHTML = '';

      this.documents.forEach(function (doc) {
        var active = ACTIVE.indexOf(doc.status) !== -1;
        var item = document.createElement('div');
        item.className = 'doc-item' + (active ? ' is-active' : '') + (doc.status === 'failed' ? ' is-failed' : '');
        item.setAttribute('data-doc-id', doc.id);

        var icon = document.createElement('span');
        icon.className = 'doc-item-icon';
        icon.innerHTML = '<i class="bi bi-file-earmark-pdf"></i>';
        item.appendChild(icon);

        var main = document.createElement('div');
        main.className = 'doc-item-main';

        if (doc.status === 'completed' && doc.url) {
          var link = document.createElement('a');
          link.className = 'doc-item-name';
          link.href = doc.url;
          link.target = '_blank';
          link.rel = 'noopener';
          link.title = 'Open ' + doc.original_name;
          link.textContent = doc.original_name;
          main.appendChild(link);
        } else {
          var name = document.createElement('span');
          name.className = 'doc-item-name';
          name.title = doc.original_name;
          name.textContent = doc.original_name;
          main.appendChild(name);
        }

        var meta = document.createElement('div');
        meta.className = 'doc-item-meta';
        var parts = [formatBytes(doc.file_size)];
        if (doc.page_count) parts.push(doc.page_count + (doc.page_count === 1 ? ' page' : ' pages'));
        meta.appendChild(document.createTextNode(parts.join(' · ') + ' · '));

        var status = document.createElement('span');
        status.className = 'doc-status doc-status-' + doc.status;
        var label = doc.status_label || doc.status;
        if (doc.status === 'embedding') label = 'Embeddings ' + clampPercent(doc.progress) + '%';
        else if (doc.status === 'processing') label = 'Processing ' + clampPercent(doc.progress) + '%';
        status.textContent = label;
        meta.appendChild(status);
        main.appendChild(meta);

        if (active) {
          var progress = document.createElement('div');
          progress.className = 'doc-progress';
          progress.setAttribute('role', 'progressbar');
          progress.setAttribute('aria-valuemin', '0');
          progress.setAttribute('aria-valuemax', '100');
          progress.setAttribute('aria-valuenow', String(clampPercent(doc.progress)));
          var bar = document.createElement('span');
          bar.style.width = clampPercent(doc.progress) + '%';
          progress.appendChild(bar);
          main.appendChild(progress);
        }
        if (doc.status === 'failed' && doc.error) {
          var error = document.createElement('div');
          error.className = 'doc-item-error';
          error.textContent = doc.error;
          error.title = doc.error;
          main.appendChild(error);
        }
        item.appendChild(main);

        if (doc.status === 'failed') {
          var retry = document.createElement('button');
          retry.type = 'button';
          retry.className = 'doc-retry';
          retry.setAttribute('data-id', doc.id);
          retry.setAttribute('aria-label', 'Retry ' + doc.original_name);
          retry.title = self._uploading ? 'Wait for the upload to finish' : 'Retry processing';
          retry.disabled = self._uploading;
          retry.innerHTML = '<i class="bi bi-arrow-clockwise"></i>';
          item.appendChild(retry);
        }

        var remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'doc-remove';
        remove.setAttribute('data-id', doc.id);
        remove.setAttribute('aria-label', 'Remove ' + doc.original_name);
        remove.title = active ? 'Wait until processing finishes to remove this PDF' : (self._uploading ? 'Wait for the upload to finish' : 'Remove PDF');
        remove.disabled = active || self._uploading;
        remove.innerHTML = '<i class="bi bi-x-lg"></i>';
        item.appendChild(remove);
        list.appendChild(item);
      });
    }
  };

  document.addEventListener('click', async function (event) {
    var retryButton = event.target.closest('.doc-retry');
    if (retryButton && !retryButton.disabled) {
      var retryList = document.getElementById('documentList');
      if (!retryList || !retryList.contains(retryButton)) return;
      var retryId = Number(retryButton.getAttribute('data-id'));
      var retryDoc = NiraUpload.documents.find(function (item) { return item.id === retryId; });
      if (!retryDoc) return;
      retryButton.disabled = true;
      try {
        var retryResponse = await fetch('/api/documents/' + retryId + '/retry', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'X-CSRF-Token': NiraUpload.csrf, 'Accept': 'application/json' }
        });
        var retryData = null;
        try { retryData = await retryResponse.json(); } catch (error) { retryData = null; }
        if (!retryResponse.ok) throw new Error((retryData && retryData.error) || 'Could not retry this PDF.');
        NiraUpload._toast('Retrying "' + retryDoc.original_name + '". Processing has started.', 'success');
        await NiraUpload.refreshDocuments();
      } catch (error) {
        retryButton.disabled = false;
        NiraUpload._toast(error.message || 'Could not retry this PDF.', 'error');
      }
      return;
    }

    var button = event.target.closest('.doc-remove');
    if (!button || button.disabled) return;
    var list = document.getElementById('documentList');
    if (!list || !list.contains(button)) return;
    var id = Number(button.getAttribute('data-id'));
    var doc = NiraUpload.documents.find(function (item) { return item.id === id; });
    if (!doc) return;

    var confirmed = true;
    if (typeof NiraUpload.confirmDelete === 'function') {
      try { confirmed = await NiraUpload.confirmDelete(doc); } catch (error) { confirmed = false; }
    }
    if (!confirmed) return;

    button.disabled = true;
    try {
      var response = await fetch('/api/documents/' + id, {
        method: 'DELETE',
        credentials: 'same-origin',
        headers: { 'X-CSRF-Token': NiraUpload.csrf, 'Accept': 'application/json' }
      });
      var data = null;
      try { data = await response.json(); } catch (error) { data = null; }
      if (!response.ok) throw new Error((data && data.error) || 'Could not remove the document.');
      NiraUpload._toast('Removed "' + doc.original_name + '".', 'success');
      await NiraUpload.refreshDocuments();
    } catch (error) {
      button.disabled = false;
      NiraUpload._toast(error.message || 'Could not remove the document.', 'error');
    }
  });

  window.NiraUpload = NiraUpload;
})();
