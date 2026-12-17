import { getIntegrations, getOAuthStatus, disconnectOAuth } from './admin-api';
import type { Integration } from '../types';

// Keyed by service; an extra Google account's key adds ":<account>".
const DESCRIPTIONS: Record<string, string> = {
  ticktick: 'Task management',
  google_calendar: 'Calendar events',
  google_gmail: 'Email, drafts and Google Groups',
};

function createCard(service: Integration): HTMLElement {
  const description = DESCRIPTIONS[service.key.split(':')[0]] ?? '';
  const card = document.createElement('div');
  card.className = 'bg-gray-800 rounded-lg p-4 border border-gray-700';
  card.innerHTML = `
    <div class="flex items-center justify-between mb-2">
      <div>
        <h3 class="text-white font-medium">${service.label}</h3>
        <p class="text-gray-400 text-sm">${description}</p>
      </div>
      <span class="status-badge px-2 py-0.5 rounded text-xs font-medium bg-gray-600 text-gray-300">Loading...</span>
    </div>
    <div class="flex items-center gap-2 mt-3">
      <span class="expires-text text-xs text-gray-500"></span>
      <span class="flex-1"></span>
      <button class="connect-btn hidden px-3 py-1 bg-blue-600 hover:bg-blue-700 text-white rounded text-sm font-medium">Connect</button>
      <button class="refresh-btn hidden px-3 py-1 bg-yellow-600 hover:bg-yellow-700 text-white rounded text-sm font-medium">Reconnect</button>
      <button class="disconnect-btn hidden px-3 py-1 bg-red-600 hover:bg-red-700 text-white rounded text-sm font-medium">Disconnect</button>
    </div>
  `;

  const badge = card.querySelector('.status-badge')!;
  const expiresText = card.querySelector('.expires-text')!;
  const connectBtn = card.querySelector('.connect-btn') as HTMLButtonElement;
  const refreshBtn = card.querySelector('.refresh-btn') as HTMLButtonElement;
  const disconnectBtn = card.querySelector('.disconnect-btn') as HTMLButtonElement;

  // Use return_to=/ since the popup will be closed anyway
  const authUrl = `${service.authorize_url}${service.authorize_url.includes('?') ? '&' : '?'}return_to=/`;

  function openAuthPopup() {
    const popup = window.open(authUrl, '_blank', 'width=600,height=700');
    // Poll for status change while popup is open
    const pollInterval = setInterval(async () => {
      if (popup && popup.closed) {
        clearInterval(pollInterval);
        await refreshStatus();
        return;
      }
      try {
        const status = await getOAuthStatus(service);
        if (status.connected && !status.expired) {
          clearInterval(pollInterval);
          if (popup && !popup.closed) popup.close();
          await refreshStatus();
        }
      } catch {
        // ignore polling errors
      }
    }, 2000);
  }

  connectBtn.addEventListener('click', openAuthPopup);
  refreshBtn.addEventListener('click', openAuthPopup);

  disconnectBtn.addEventListener('click', async () => {
    if (!confirm(`Disconnect ${service.label}?`)) return;
    try {
      await disconnectOAuth(service);
      refreshStatus();
    } catch (e) {
      alert(`Error: ${e instanceof Error ? e.message : e}`);
    }
  });

  async function refreshStatus() {
    try {
      const status = await getOAuthStatus(service);
      if (status.connected) {
        // If token expired but has refresh token, it will auto-refresh on next use
        const needsReconnect = status.expired && !status.has_refresh_token;
        const isHealthy = !status.expired || status.has_refresh_token;

        if (needsReconnect) {
          badge.textContent = 'Needs Reconnect';
          badge.className = 'status-badge px-2 py-0.5 rounded text-xs font-medium bg-yellow-900 text-yellow-300';
        } else {
          badge.textContent = 'Connected';
          badge.className = 'status-badge px-2 py-0.5 rounded text-xs font-medium bg-green-900 text-green-300';
        }

        if (status.has_refresh_token) {
          expiresText.textContent = 'Token refreshes automatically';
        } else if (status.expires_at) {
          expiresText.textContent = `Expires: ${new Date(status.expires_at).toLocaleString()}`;
        } else {
          expiresText.textContent = '';
        }

        connectBtn.classList.add('hidden');
        refreshBtn.classList.toggle('hidden', isHealthy);
        disconnectBtn.classList.remove('hidden');
      } else {
        badge.textContent = 'Disconnected';
        badge.className = 'status-badge px-2 py-0.5 rounded text-xs font-medium bg-gray-600 text-gray-300';
        expiresText.textContent = '';
        connectBtn.classList.remove('hidden');
        refreshBtn.classList.add('hidden');
        disconnectBtn.classList.add('hidden');
      }
    } catch {
      badge.textContent = 'Error';
      badge.className = 'status-badge px-2 py-0.5 rounded text-xs font-medium bg-red-900 text-red-300';
      connectBtn.classList.remove('hidden');
      refreshBtn.classList.add('hidden');
      disconnectBtn.classList.add('hidden');
    }
  }

  refreshStatus();
  return card;
}

export async function initOAuthSection(container: HTMLElement): Promise<void> {
  container.innerHTML = '<h2 class="text-lg font-semibold text-white mb-4">Service Connections</h2>';
  const grid = document.createElement('div');
  grid.className = 'grid gap-4 max-w-2xl';
  container.appendChild(grid);
  try {
    for (const integration of await getIntegrations()) {
      grid.appendChild(createCard(integration));
    }
  } catch (e) {
    grid.textContent = `Error: ${e instanceof Error ? e.message : e}`;
    grid.className = 'text-red-400 text-sm';
  }
}
