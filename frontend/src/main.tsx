import './theme/tokens.css';
import './theme/global.css';
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { App } from './App';
import { ErrorBoundary } from './components/ErrorBoundary';
import { EpubEditorWindow } from './pages/general-tools/EpubEditorWindow';

const rootElement = document.getElementById('root');
if (!rootElement) {
  throw new Error('Root element #root not found');
}

createRoot(rootElement).render(
  <StrictMode>
    <ErrorBoundary>
      {new URLSearchParams(window.location.search).get('epub-editor') === '1' ? <EpubEditorWindow /> : <App />}
    </ErrorBoundary>
  </StrictMode>,
);
