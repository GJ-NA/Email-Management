(function () {
  const REQUEST_TIMEOUT_MS = 15000;
  let cachedCsrfToken = '';
  let cachedSessionServerUrl = '';

  function trimUrl(serverUrl) {
    return String(serverUrl || '').trim().replace(/\/+$/, '');
  }

  function isLoopbackHost(hostname) {
    const host = String(hostname || '').trim().toLowerCase().replace(/^\[|\]$/g, '');
    return host === 'localhost' || host === '127.0.0.1' || host === '::1' || host.endsWith('.localhost');
  }

  function validateServerUrl(serverUrl) {
    const trimmed = trimUrl(serverUrl);
    if (!trimmed) {
      throw new Error('请先填写服务地址');
    }
    let parsed;
    try {
      parsed = new URL(trimmed);
    } catch {
      throw new Error('服务地址格式无效');
    }
    if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
      throw new Error('服务地址仅支持 HTTPS（本机可使用 HTTP）');
    }
    if (parsed.protocol === 'http:' && !isLoopbackHost(parsed.hostname)) {
      throw new Error('远程服务地址必须使用 HTTPS，仅本机 localhost / 127.0.0.1 允许 HTTP');
    }
    return trimmed;
  }

  function resolveSameOriginLaunchUrl(rawLaunchUrl, serverUrl) {
    const base = new URL(serverUrl);
    const resolved = new URL(String(rawLaunchUrl || ''), base);
    if (resolved.origin !== base.origin || (resolved.protocol !== 'https:' && resolved.protocol !== 'http:')) {
      throw new Error('服务端返回了非同源的登录跳转地址，已拒绝打开');
    }
    return resolved.href;
  }

  function buildOriginPattern(serverUrl) {
    const parsed = new URL(validateServerUrl(serverUrl));
    return `${parsed.protocol}//${parsed.host}/*`;
  }

  function requestPermission(permissions) {
    return new Promise((resolve) => {
      chrome.permissions.request(permissions, (granted) => {
        resolve(granted === true);
      });
    });
  }

  function containsPermission(permissions) {
    return new Promise((resolve) => {
      chrome.permissions.contains(permissions, (granted) => {
        resolve(granted === true);
      });
    });
  }

  async function ensureHostPermission(serverUrl) {
    const origin = buildOriginPattern(serverUrl);
    const permissions = { origins: [origin] };
    if (await containsPermission(permissions)) {
      return true;
    }
    return requestPermission(permissions);
  }

  async function fetchRaw(url, options = {}) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), options.timeoutMs || REQUEST_TIMEOUT_MS);
    const requestOptions = {
      ...options,
      credentials: 'include',
      signal: controller.signal,
    };
    delete requestOptions.timeoutMs;

    try {
      return await fetch(url, requestOptions);
    } finally {
      clearTimeout(timer);
    }
  }

  async function fetchJson(url, options = {}) {
    const response = await fetchRaw(url, options);
    let payload = null;
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }

    if (!response.ok) {
      const message = payload && (payload.error || payload.message)
        ? (payload.error || payload.message)
        : `HTTP ${response.status}`;
      const error = new Error(message);
      error.status = response.status;
      error.payload = payload;
      throw error;
    }
    return payload;
  }

  async function fetchText(url, options = {}) {
    const response = await fetchRaw(url, options);
    const text = await response.text();
    if (!response.ok) {
      let message = `HTTP ${response.status}`;
      let payload = null;
      try {
        payload = JSON.parse(text);
      } catch {
        payload = null;
      }
      if (payload && (payload.error || payload.message)) {
        message = payload.error || payload.message;
      }
      const error = new Error(message);
      error.status = response.status;
      error.payload = payload;
      throw error;
    }
    return text;
  }

  function friendlyError(error) {
    if (error && error.name === 'AbortError') {
      return '请求超时，请检查服务地址或网络';
    }
    if (error instanceof TypeError && /fetch/i.test(error.message)) {
      return '无法连接服务端，请检查地址和浏览器权限';
    }
    return (error && error.message) || '未知错误';
  }

  function isMissingExtensionLogin(error) {
    const message = String((error && error.message) || '').toLowerCase();
    return message.includes('404 not found') || message.includes('not found on the server');
  }

  async function loginForLaunch(config, nextPath = '/') {
    const serverUrl = validateServerUrl(config.serverUrl);
    const password = String(config.password || '');
    if (!password) {
      throw new Error('请先填写登录密码');
    }

    const granted = await ensureHostPermission(serverUrl);
    if (!granted) {
      throw new Error('需要允许访问服务地址后才能继续');
    }

    const payload = await fetchJson(`${serverUrl}/api/extension/login`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        password,
        next: nextPath || '/',
      }),
    });

    if (!payload || payload.success === false || !payload.launch_url) {
      throw new Error((payload && (payload.error || payload.message)) || '登录失败');
    }

    return {
      launchUrl: resolveSameOriginLaunchUrl(payload.launch_url, serverUrl),
      expiresIn: payload.expires_in || 60,
    };
  }

  async function loginWithPasswordSession(config) {
    const serverUrl = validateServerUrl(config.serverUrl);
    const password = String(config.password || '');
    if (!password) {
      throw new Error('请先填写服务地址和登录密码');
    }

    const granted = await ensureHostPermission(serverUrl);
    if (!granted) {
      throw new Error('需要允许访问服务地址后才能继续');
    }

    const payload = await fetchJson(`${serverUrl}/login`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password }),
    });

    if (!payload || payload.success !== true) {
      throw new Error((payload && (payload.error || payload.message)) || '登录失败');
    }
    return true;
  }

  async function openConsole(config, nextPath = '/') {
    const targetUrl = await getEmbeddedConsoleUrl(config, nextPath);
    window.open(targetUrl, '_blank', 'noopener,noreferrer');
    return { launchUrl: targetUrl };
  }

  async function getEmbeddedConsoleUrl(config, nextPath = '/') {
    const serverUrl = trimUrl(config.serverUrl);
    try {
      const result = await loginForLaunch(config, nextPath);
      return result.launchUrl;
    } catch (error) {
      if (!isMissingExtensionLogin(error)) {
        throw error;
      }
      await loginWithPasswordSession(config);
      return `${serverUrl}${nextPath || '/'}`;
    }
  }

  async function getCsrfToken(config) {
    const serverUrl = trimUrl(config.serverUrl);
    const payload = await fetchJson(`${serverUrl}/api/csrf-token`, {
      method: 'GET',
    });
    cachedCsrfToken = payload && payload.csrf_token ? payload.csrf_token : '';
    return cachedCsrfToken;
  }

  async function ensureSession(config, { force = false } = {}) {
    const serverUrl = validateServerUrl(config.serverUrl);

    const granted = await ensureHostPermission(serverUrl);
    if (!granted) {
      throw new Error('需要允许访问服务地址后才能继续');
    }

    if (!force && cachedSessionServerUrl === serverUrl && cachedCsrfToken) {
      return true;
    }

    try {
      await getCsrfToken(config);
      cachedSessionServerUrl = serverUrl;
      return true;
    } catch {
      cachedCsrfToken = '';
      cachedSessionServerUrl = '';
    }

    try {
      const launch = await loginForLaunch(config, '/');
      await fetchRaw(launch.launchUrl, { method: 'GET' });
      await getCsrfToken(config);
      cachedSessionServerUrl = serverUrl;
      return true;
    } catch (error) {
      if (!isMissingExtensionLogin(error)) {
        cachedCsrfToken = '';
        cachedSessionServerUrl = '';
      }
    }

    await loginWithPasswordSession(config);
    await getCsrfToken(config);
    cachedSessionServerUrl = serverUrl;
    return true;
  }

  function isSessionOrCsrfError(error) {
    if (!error) return false;
    if (error.status === 401) return true;
    if (error.status === 400 && error.payload && error.payload.csrf_error) return true;
    return false;
  }

  async function apiRequest(config, path, options = {}) {
    const serverUrl = trimUrl(config.serverUrl);
    const method = String(options.method || 'GET').toUpperCase();
    const baseHeaders = { ...(options.headers || {}) };
    let body = options.body;

    if (body && typeof body !== 'string') {
      baseHeaders['Content-Type'] = 'application/json';
      body = JSON.stringify(body);
    }

    const normalizedPath = String(path || '').startsWith('/') ? path : `/${path}`;
    const execute = async (forceRefreshSession) => {
      await ensureSession(config, { force: forceRefreshSession });
      const headers = { ...baseHeaders };
      if (method !== 'GET' && method !== 'HEAD' && cachedCsrfToken) {
        headers['X-CSRFToken'] = cachedCsrfToken;
      }
      return fetchJson(`${serverUrl}${normalizedPath}`, {
        method,
        headers,
        body,
        timeoutMs: options.timeoutMs,
      });
    };

    try {
      return await execute(false);
    } catch (error) {
      if (isSessionOrCsrfError(error)) {
        cachedCsrfToken = '';
        cachedSessionServerUrl = '';
        return execute(true);
      }
      throw error;
    }
  }

  async function apiTextRequest(config, path, options = {}) {
    const serverUrl = trimUrl(config.serverUrl);
    const method = String(options.method || 'GET').toUpperCase();
    const baseHeaders = { ...(options.headers || {}) };
    let body = options.body;

    if (body && typeof body !== 'string') {
      baseHeaders['Content-Type'] = 'application/json';
      body = JSON.stringify(body);
    }

    const normalizedPath = String(path || '').startsWith('/') ? path : `/${path}`;
    const execute = async (forceRefreshSession) => {
      await ensureSession(config, { force: forceRefreshSession });
      const headers = { ...baseHeaders };
      if (method !== 'GET' && method !== 'HEAD' && cachedCsrfToken) {
        headers['X-CSRFToken'] = cachedCsrfToken;
      }
      return fetchText(`${serverUrl}${normalizedPath}`, {
        method,
        headers,
        body,
        timeoutMs: options.timeoutMs,
      });
    };

    try {
      return await execute(false);
    } catch (error) {
      if (isSessionOrCsrfError(error)) {
        cachedCsrfToken = '';
        cachedSessionServerUrl = '';
        return execute(true);
      }
      throw error;
    }
  }

  async function apiStreamRequest(config, path, onEvent, options = {}) {
    const serverUrl = trimUrl(config.serverUrl);
    const method = String(options.method || 'GET').toUpperCase();
    const headers = { ...(options.headers || {}) };
    let body = options.body;

    if (body && typeof body !== 'string') {
      headers['Content-Type'] = 'application/json';
      body = JSON.stringify(body);
    }

    await ensureSession(config);
    if (method !== 'GET' && method !== 'HEAD' && cachedCsrfToken) {
      headers['X-CSRFToken'] = cachedCsrfToken;
    }

    const normalizedPath = String(path || '').startsWith('/') ? path : `/${path}`;
    const response = await fetchRaw(`${serverUrl}${normalizedPath}`, {
      method,
      headers,
      body,
      timeoutMs: options.timeoutMs || 10 * 60 * 1000,
    });

    if (!response.ok) {
      const text = await response.text();
      let payload = null;
      try {
        payload = JSON.parse(text);
      } catch {
        payload = null;
      }
      const message = payload && (payload.error || payload.message)
        ? (payload.error || payload.message)
        : `HTTP ${response.status}`;
      const error = new Error(message);
      error.status = response.status;
      error.payload = payload;
      throw error;
    }

    function emitBlock(block) {
      const dataLines = block
        .split(/\r?\n/)
        .filter((line) => line.startsWith('data:'))
        .map((line) => line.slice(5).trimStart());
      if (!dataLines.length) return;
      const rawData = dataLines.join('\n').trim();
      if (!rawData) return;
      try {
        onEvent(JSON.parse(rawData));
      } catch {
        onEvent({ type: 'message', message: rawData });
      }
    }

    if (!response.body || !response.body.getReader) {
      const text = await response.text();
      text.split(/\n\n+/).forEach(emitBlock);
      return true;
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const blocks = buffer.split(/\n\n+/);
      buffer = blocks.pop() || '';
      blocks.forEach(emitBlock);
    }

    buffer += decoder.decode();
    if (buffer.trim()) {
      emitBlock(buffer);
    }
    return true;
  }

  async function logoutSession(config) {
    const serverUrl = validateServerUrl(config.serverUrl);
    try {
      await apiRequest({ ...config, serverUrl }, '/logout', {
        method: 'POST',
        headers: { Accept: 'application/json' },
      });
    } finally {
      cachedCsrfToken = '';
      cachedSessionServerUrl = '';
    }
    return true;
  }

  window.OutlookExtensionApi = {
    trimUrl,
    validateServerUrl,
    ensureHostPermission,
    loginForLaunch,
    loginWithPasswordSession,
    logoutSession,
    openConsole,
    getEmbeddedConsoleUrl,
    getCsrfToken,
    ensureSession,
    apiRequest,
    apiTextRequest,
    apiStreamRequest,
    friendlyError,
    isMissingExtensionLogin,
  };
})();
