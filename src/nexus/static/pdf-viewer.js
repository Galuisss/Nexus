import { locale } from './i18n.js';

const workerUrl = '/static/vendor/pdfjs-6.5.438/build/pdf.worker.mjs';
const rendererUrl = '/static/vendor/pdfjs-6.5.438/build/pdf.renderer.mjs';
const viewerUrl = '/static/vendor/pdfjs-6.5.438/web/viewer.html';
const pdfLanguage = () => locale() === 'en' ? 'en-US' : 'zh-CN';

export class PDFPreview {
  constructor({ blob, name, position, onChange, onDownload }) {
    this.position = position;
    this.frame = document.createElement('iframe');
    this.frame.className = 'files-pdf';
    this.frame.title = name;
    this.url = URL.createObjectURL(new Blob([blob], { type: 'application/pdf' }));
    this.ready = new Promise(resolve => { this.resolveReady = resolve; });
    this.abort = new AbortController();
    document.addEventListener('webviewerloaded', event => {
      const source = event.detail.source;
      if (source !== this.frame.contentWindow) return;
      const app = this.application = source.PDFViewerApplication;
      source.PDFViewerApplicationOptions.setAll({
        disablePreferences: true, disableHistory: true, viewOnLoad: 1,
        annotationEditorMode: -1, enableScripting: false, externalLinkTarget: 2,
        localeProperties: { lang: pdfLanguage() },
        sidebarViewOnLoad: position?.sidebarView ?? 0,
        workerSrc: workerUrl,
        rendererSrc: rendererUrl,
      });
      app.initialBookmark = position?.hash || null;
      app.initialRotation = position?.rotation || 0;
      source.document.documentElement.lang = pdfLanguage();
      let languageUpdate = Promise.resolve();
      const syncLanguage = () => {
        languageUpdate = languageUpdate.then(async () => {
          await app.initializedPromise;
          if (this.abort.signal.aborted) return;
          const lang = pdfLanguage();
          if (app.l10n.getLanguage() === lang.toLowerCase()) return;
          await app.l10n.setLanguage(lang);
        }).catch(error => console.error('Nexus PDF language:', error));
      };
      window.addEventListener('nexus:languagechange', syncLanguage, { signal: this.abort.signal });
      syncLanguage();
      const syncTheme = () => {
        source.document.documentElement.style.colorScheme = getComputedStyle(document.documentElement).colorScheme;
      };
      syncTheme();
      this.themeObserver = new MutationObserver(syncTheme);
      this.themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
      matchMedia('(prefers-color-scheme: dark)').addEventListener('change', syncTheme, { signal: this.abort.signal });
      app.initializedPromise.then(() => {
        if (this.abort.signal.aborted) return;
        app.download = async () => onDownload();
        app.eventBus.on('updateviewarea', ({ location }) => {
          if (this.abort.signal.aborted || !this.initialized || !this.frame.getClientRects().length) return;
          this.position = {
            hash: location.pdfOpenParams.slice(1), rotation: location.rotation,
            sidebarView: app.viewsManager.visibleView,
          };
          onChange();
        });
        app.eventBus.on('sidebarviewchanged', ({ view }) => {
          if (this.abort.signal.aborted || !this.initialized) return;
          this.position = { ...this.position, sidebarView: view };
          onChange();
        });
        app.eventBus.on('documentinit', () => {
          this.initialized = true;
          app.pdfViewer.update();
          this.resolveReady();
        });
        app.eventBus.on('documenterror', () => this.resolveReady());
      });
    }, { signal: this.abort.signal });
    const src = new URL(viewerUrl, location.origin);
    src.searchParams.set('file', this.url);
    this.frame.src = `${src.pathname}${src.search}`;
  }

  destroy() {
    this.abort.abort();
    this.themeObserver?.disconnect();
    this.resolveReady();
    this.application?.close();
    URL.revokeObjectURL(this.url);
  }
}
