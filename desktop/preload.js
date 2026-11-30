// Мост между окном и страницей: только адрес API, никаких прав Node в самой странице.
const { contextBridge, ipcRenderer } = require('electron');

const api = new URLSearchParams(window.location.search).get('api') || 'http://127.0.0.1:8000';
// Ключ машины приходит из main.js (env ORDERS_API_KEY или desktop/api-key.txt), не из кода.
const apiKey = new URLSearchParams(window.location.search).get('key') || '';

contextBridge.exposeInMainWorld('desktop', {
  // Kwork отдаёт ленту только браузеру: окно снимает карточки, разбирает их ядро.
  kworkCards: () => ipcRenderer.invoke('sources:kwork'),
  apiBase: api.replace(/\/$/, ''),
  apiKey,
});
