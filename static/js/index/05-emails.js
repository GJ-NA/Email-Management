        /* global EMAIL_DETAIL_REQUEST_TIMEOUT_MS, EMAIL_LIST_REQUEST_TIMEOUT_MS, MAX_RECENT_EMAILS_LIMIT, adjustIframeHeight, applyEmailListCache, closeMobilePanels, closeNavbarActionsMenu, copyCurrentEmail, currentAccount, currentAccountType, currentEmailDetail, currentEmailId, currentEmails, currentFolder, currentMethod, currentSkip, emailListCache, escapeHtml, fetchWithTimeout, formatDate, getEmailListCacheEntry, getFolderDisplayName, getNextEmailSkipFromCache, handleApiError, hasMoreEmails, invalidateEmailListCache, isNormalMailLocalRetentionEnabled, isTempEmailGroup, isTimeoutAbortError, loadCloudflareGlobalMessages, mergeFolderSummaries, normalizeFolderSummaries, renderCloudflareGlobalFilterBar, renderEmptyStateMarkup, scheduleEmailListLoadCheck, showEmailFetchErrorModal, showMobileEmailDetail, showToast, updateMobileContext, updateModalBodyState */

        // ==================== 邮件相关 ====================

        function isNormalMailboxListRequest() {
            return !isTempEmailGroup && currentMethod !== 'cloudflare-admin';
        }

        const backgroundMailboxSyncs = new Map();
        const pendingNewMailSyncs = new Map();
        const BACKGROUND_MAIL_ERROR_MODAL_COOLDOWN_MS = 5 * 60 * 1000;
        let lastBackgroundMailErrorModal = { key: '', shownAt: 0 };
        const normalDetailIframeResizeResources = { timers: [], observer: null };
        const fullscreenIframeResizeResources = { timers: [], observer: null };
        const NEW_EMAIL_HIGHLIGHT_CLEAR_DELAY_MS = 3500;

        function cleanupIframeResizeResources(resources) {
            (resources.timers || []).forEach(timerId => window.clearTimeout(timerId));
            resources.timers = [];
            if (resources.observer) {
                resources.observer.disconnect();
                resources.observer = null;
            }
            if (resources.resizeObserver) {
                resources.resizeObserver.disconnect();
                resources.resizeObserver = null;
            }
        }

        function cleanupNormalDetailIframeResizeResources() {
            cleanupIframeResizeResources(normalDetailIframeResizeResources);
        }

        function cleanupFullscreenIframeResizeResources() {
            cleanupIframeResizeResources(fullscreenIframeResizeResources);
        }

        function getNormalMailboxRemoteMethod() {
            const cacheMethod = getEmailListCacheEntry(currentAccount, currentFolder)?.remote_method;
            return cacheMethod || currentMethod;
        }

        function getRemoteMailboxMethodFallback() {
            const method = String(getNormalMailboxRemoteMethod() || '').trim().toLowerCase();
            return ['graph', 'imap', 'pop3'].includes(method) ? method : 'graph';
        }

        function getCurrentEmailRemoteActionMethod(emailItem = {}) {
            const idMode = String(emailItem?.id_mode || emailItem?.idMode || '').trim().toLowerCase();
            if (idMode === 'graph') {
                return 'graph';
            }
            if (idMode === 'uid' || idMode === 'sequence') {
                return 'imap';
            }
            if (idMode === 'uidl' || idMode === 'number') {
                return 'pop3';
            }
            return getRemoteMailboxMethodFallback();
        }

        function buildEmailListRequestUrl(email, params = {}) {
            const query = new URLSearchParams(params);
            return `/api/emails/${encodeURIComponent(email)}?${query.toString()}`;
        }

        let isEmailListLoading = false;

        function setEmailListLoadingState(isLoading, options = {}) {
            const refreshBtn = document.querySelector('.refresh-btn');
            const passportRefreshBtn = document.getElementById('passportQuickRefreshBtn');
            const folderTabs = document.querySelectorAll('.folder-tab');
            const isBackgroundSync = options.background === true;
            isEmailListLoading = Boolean(isLoading && !isBackgroundSync);

            if (refreshBtn) {
                refreshBtn.disabled = isLoading && !isBackgroundSync;
                refreshBtn.classList.toggle('spinning', isLoading);
                refreshBtn.title = isLoading
                    ? (isBackgroundSync ? '本地保留邮件已显示，正在后台同步远程邮件' : '正在获取邮件...')
                    : '获取邮件';
                refreshBtn.toggleAttribute('aria-busy', isLoading);
            }
            if (passportRefreshBtn) {
                passportRefreshBtn.disabled = isLoading && !isBackgroundSync;
                passportRefreshBtn.textContent = isLoading
                    ? (isBackgroundSync ? '后台同步中...' : '同步中...')
                    : '刷新收件';
            }
            folderTabs.forEach(tab => {
                tab.disabled = isLoading && !isBackgroundSync;
                tab.title = isLoading && isBackgroundSync
                    ? '本地保留邮件已显示，后台同步进行中'
                    : '';
            });
            if (!isBackgroundSync && (!Array.isArray(currentEmails) || currentEmails.length === 0)) {
                renderEmailFilmstrip(currentEmails, null, { loading: isEmailListLoading });
            }
        }

        function isCurrentMailboxContext(context) {
            return currentAccount === context.account && currentFolder === context.folder;
        }

        function updateEmailListHeader(methodLabel, emailCount) {
            const methodTag = document.getElementById('methodTag');
            if (methodTag) {
                methodTag.textContent = methodLabel;
                methodTag.style.display = 'inline';
            }

            const emailCountEl = document.getElementById('emailCount');
            if (emailCountEl) {
                emailCountEl.textContent = `(${emailCount})`;
            }
        }

        function setMailSyncStatus(message = '') {
            const status = document.getElementById('mailSyncStatus');
            if (!status) {
                return;
            }

            status.textContent = message;
            status.hidden = !message;
        }

        function getEmailListMethodMetadata(data, options = {}) {
            const requestMethod = String(data.request_method || '').trim().toLowerCase();
            const optionMethod = String(options.method || '').trim().toLowerCase();
            const method = requestMethod || optionMethod || (
                data.method === 'Graph API' ? 'graph' : (data.method === 'POP3' ? 'pop3' : 'imap')
            );
            return {
                method,
                remoteMethod: method === 'local' ? getRemoteMailboxMethodFallback() : method,
                methodLabel: options.methodLabel || data.method || method,
                disableLoadMore: options.disableLoadMore === true
            };
        }

        function getEmailMessageStableKey(emailItem, fallbackFolder = currentFolder) {
            const id = String(emailItem?.id || '').trim();
            if (!id) {
                return '';
            }

            const folder = String(emailItem?.folder || fallbackFolder || '').trim().toLowerCase();
            const idMode = String(emailItem?.id_mode || emailItem?.idMode || '').trim().toLowerCase();
            return `${folder}::${idMode}::${id}`;
        }

        function getEmailListTimestamp(emailItem) {
            const timestamp = Date.parse(emailItem?.date || emailItem?.received_at || '');
            return Number.isNaN(timestamp) ? 0 : timestamp;
        }

        function mergeEmailListByStableKey(existingEmails, incomingEmails, fallbackFolder = currentFolder) {
            const mergedEmails = [];
            const indexByKey = new Map();
            const newEmails = [];

            (existingEmails || []).forEach(emailItem => {
                const key = getEmailMessageStableKey(emailItem, fallbackFolder);
                if (key) {
                    indexByKey.set(key, mergedEmails.length);
                }
                mergedEmails.push(emailItem);
            });

            (incomingEmails || []).forEach(emailItem => {
                const key = getEmailMessageStableKey(emailItem, fallbackFolder);
                if (key && indexByKey.has(key)) {
                    const index = indexByKey.get(key);
                    mergedEmails[index] = { ...mergedEmails[index], ...emailItem };
                    return;
                }

                if (key) {
                    indexByKey.set(key, mergedEmails.length);
                }
                mergedEmails.push(emailItem);
                newEmails.push(emailItem);
            });

            const recentLimit = typeof MAX_RECENT_EMAILS_LIMIT === 'number' ? MAX_RECENT_EMAILS_LIMIT : 30;
            mergedEmails.sort((left, right) => getEmailListTimestamp(right) - getEmailListTimestamp(left));
            return { emails: mergedEmails.slice(0, recentLimit), newEmails };
        }

        function cacheEmailListResponse(cacheKey, data, method, methodLabel, options = {}) {
            const recentLimit = typeof MAX_RECENT_EMAILS_LIMIT === 'number' ? MAX_RECENT_EMAILS_LIMIT : 30;
            const emails = (Array.isArray(data.emails) ? data.emails : []).slice(0, recentLimit);
            const disableLoadMore = options.disableLoadMore !== false;
            const folderSummaries = options.folderSummaries || data.folder_summaries;
            emailListCache[cacheKey] = {
                emails,
                has_more: disableLoadMore ? false : data.has_more === true,
                skip: emails.length,
                method,
                method_label: methodLabel,
                derived_from: null,
                local_retention: data.local_retention === true,
                local_retention_count: Number(data.count) || emails.length,
                folder_summaries: currentFolder === 'all'
                    ? normalizeFolderSummaries(folderSummaries)
                    : undefined
            };

            if (options.remoteMethod) {
                emailListCache[cacheKey].remote_method = options.remoteMethod;
            }
        }

        function applyEmailListResponse(cacheKey, data, options = {}) {
            const recentLimit = typeof MAX_RECENT_EMAILS_LIMIT === 'number' ? MAX_RECENT_EMAILS_LIMIT : 30;
            const emails = (Array.isArray(data.emails) ? data.emails : []).slice(0, recentLimit);
            const { method, remoteMethod, methodLabel } = getEmailListMethodMetadata(data, options);
            const disableLoadMore = options.disableLoadMore !== false;

            currentEmails = emails;
            currentMethod = method;
            hasMoreEmails = disableLoadMore ? false : data.has_more === true;
            currentSkip = currentEmails.length;

            cacheEmailListResponse(cacheKey, { ...data, emails: currentEmails }, method, methodLabel, {
                disableLoadMore,
                remoteMethod
            });
            updateEmailListHeader(methodLabel, currentEmails.length);
            renderEmailList(currentEmails);
            maybeAutoOpenFirstDesktopEmail();
            scheduleEmailListLoadCheck(80);
        }

        function getPendingNewMailSyncKey(account = currentAccount, folder = currentFolder) {
            return `${account || ''}_${folder || 'all'}`;
        }

        function hasPendingNewMailSync(account = currentAccount, folder = currentFolder) {
            return pendingNewMailSyncs.has(getPendingNewMailSyncKey(account, folder));
        }

        function updateEmailListCacheRemoteMetadata(cacheKey, data, options = {}) {
            const existingCache = emailListCache[cacheKey];
            if (!existingCache) {
                return;
            }

            const { method, remoteMethod } = getEmailListMethodMetadata(data, options);
            existingCache.remote_method = remoteMethod || method;
            if (currentFolder === 'all' && data.folder_summaries) {
                existingCache.folder_summaries = mergeFolderSummaries(
                    existingCache.folder_summaries,
                    data.folder_summaries
                );
            }
        }

        function queuePendingNewMailSync(syncKey, cacheKey, data, options = {}) {
            const existingEmails = Array.isArray(currentEmails) ? currentEmails : [];
            const incomingEmails = Array.isArray(data.emails) ? data.emails : [];
            const mergedResult = mergeEmailListByStableKey(existingEmails, incomingEmails, options.folder);
            const newlySyncedRows = collectNewlySyncedEmailRows(data, mergedResult, options.folder);

            updateEmailListCacheRemoteMetadata(cacheKey, data, options);
            pendingNewMailSyncs.set(syncKey, {
                cacheKey,
                data,
                options: { ...options },
                newlySyncedRows
            });
            announceNewlySyncedEmailRows(data, newlySyncedRows, options.folder, syncKey);
            return mergedResult;
        }


        function applyPendingNewMailSync(syncKey = getPendingNewMailSyncKey()) {
            const pending = pendingNewMailSyncs.get(syncKey);
            if (!pending) {
                hideNewMailNotice();
                return false;
            }

            const listElement = document.getElementById('emailList');
            const previousScrollTop = listElement ? listElement.scrollTop : null;
            const mergeResult = mergeEmailListByStableKey(
                Array.isArray(currentEmails) ? currentEmails : [],
                pending.data.emails,
                pending.options.folder
            );
            const newlySyncedRows = collectNewlySyncedEmailRows(
                pending.data,
                mergeResult,
                pending.options.folder
            );
            const { method, remoteMethod, methodLabel } = getEmailListMethodMetadata(
                pending.data,
                pending.options
            );
            markNewlySyncedEmailRows(newlySyncedRows, pending.options.folder);
            currentEmails = mergeResult.emails;
            currentMethod = method;
            hasMoreEmails = false;
            currentSkip = currentEmails.length;

            cacheEmailListResponse(pending.cacheKey, { ...pending.data, emails: currentEmails }, method, methodLabel, {
                disableLoadMore: true,
                remoteMethod
            });
            updateEmailListHeader(methodLabel, currentEmails.length);
            renderEmailList(currentEmails);
            if (previousScrollTop !== null) {
                const currentListElement = document.getElementById('emailList');
                if (currentListElement) {
                    currentListElement.scrollTop = previousScrollTop;
                }
            }
            scheduleEmailListLoadCheck(80);
            requestBodyRetentionForNewRows(newlySyncedRows, pending.options.folder);
            if (newlySyncedRows.length > 0) {
                scheduleNewEmailHighlightClear();
            }
            pendingNewMailSyncs.delete(syncKey);
            hideNewMailNotice();
            return true;
        }


        function applyMergedRemoteEmailSync(cacheKey, data, options = {}) {
            const syncKey = getPendingNewMailSyncKey(options.context?.account, options.context?.folder);
            if (options.announceNewRows === true && Number(data.new_count || 0) > 0) {
                return queuePendingNewMailSync(syncKey, cacheKey, data, options);
            }

            pendingNewMailSyncs.delete(syncKey);
            hideNewMailNotice();
            const mergedResult = mergeEmailListByStableKey(currentEmails, data.emails, options.folder);
            const { method, remoteMethod, methodLabel } = getEmailListMethodMetadata(data, options);
            currentEmails = mergedResult.emails;
            currentMethod = method;
            hasMoreEmails = false;
            currentSkip = currentEmails.length;
            cacheEmailListResponse(cacheKey, { ...data, emails: currentEmails }, method, methodLabel, {
                disableLoadMore: true,
                remoteMethod
            });
            updateEmailListHeader(methodLabel, currentEmails.length);
            renderEmailList(currentEmails);
            maybeAutoOpenFirstDesktopEmail();
            scheduleEmailListLoadCheck(80);
            return mergedResult;
        }

        async function tryRenderLocalRetainedEmails(email, cacheKey) {
            if (!isNormalMailLocalRetentionEnabled()) {
                setMailSyncStatus('本地存储未启用');
                return false;
            }
            try {
                const recentLimit = typeof MAX_RECENT_EMAILS_LIMIT === 'number' ? MAX_RECENT_EMAILS_LIMIT : 30;
                const response = await fetchWithTimeout(
                    buildEmailListRequestUrl(email, {
                        source: 'local',
                        folder: currentFolder,
                        skip: 0,
                        top: recentLimit
                    }),
                    {
                        timeoutMs: EMAIL_LIST_REQUEST_TIMEOUT_MS,
                        timeoutMessage: '读取本地保留邮件超时'
                    }
                );
                const data = await response.json();
                const retainedEmails = Array.isArray(data.emails) ? data.emails : [];
                if (!data.success || retainedEmails.length === 0) {
                    return false;
                }

                applyEmailListResponse(cacheKey, data, {
                    method: 'local',
                    methodLabel: data.method || 'Local Retention'
                });
                return true;
            } catch (error) {
                return false;
            }
        }

        function buildBrowserMailFetchError(error) {
            const isTimeout = isTimeoutAbortError(error);
            const message = isTimeout
                ? '网络连接超时：邮件服务未在规定时间内响应，请检查网络、代理和服务地址'
                : '网络连接失败：浏览器无法连接邮件接口，请检查当前网络、代理和服务是否正常';
            return {
                code: isTimeout ? 'MAIL_NETWORK_TIMEOUT' : 'MAIL_NETWORK_FAILED',
                message,
                type: error?.name || 'NetworkError',
                status: isTimeout ? 504 : 0,
                category: 'network',
                details: error?.message || String(error || ''),
                trace_id: '-'
            };
        }

        function getFetchErrorMessage(error) {
            return buildBrowserMailFetchError(error).message;
        }

        function showBackgroundMailFetchErrorModal(context, details) {
            const errorFingerprint = Object.entries(details || {}).map(([method, error]) => {
                const value = error && typeof error === 'object'
                    ? (error.reason_code || error.code || error.type || error.message || 'unknown')
                    : String(error || 'unknown');
                return `${method}:${value}`;
            }).sort().join('|');
            const key = `${context?.account || ''}_${context?.folder || ''}:${errorFingerprint}`;
            const now = Date.now();
            if (
                key === lastBackgroundMailErrorModal.key
                && now - lastBackgroundMailErrorModal.shownAt < BACKGROUND_MAIL_ERROR_MODAL_COOLDOWN_MS
            ) {
                return;
            }

            lastBackgroundMailErrorModal = { key, shownAt: now };
            showEmailFetchErrorModal(details);
        }

        async function fetchRemoteEmails(email, cacheKey, options = {}) {
            const recentLimit = typeof MAX_RECENT_EMAILS_LIMIT === 'number' ? MAX_RECENT_EMAILS_LIMIT : 30;
            const requestFolder = options.folder || currentFolder;
            const requestMethod = options.method || getRemoteMailboxMethodFallback();
            const response = await fetchWithTimeout(
                buildEmailListRequestUrl(email, {
                    method: requestMethod,
                    folder: requestFolder,
                    skip: 0,
                    top: recentLimit
                }),
                {
                    timeoutMs: EMAIL_LIST_REQUEST_TIMEOUT_MS,
                    timeoutMessage: '获取邮件超时，请检查网络、代理或账号配置后重试'
                }
            );
            const data = await response.json();

            if (data.success) {
                if (!options.context || isCurrentMailboxContext(options.context)) {
                    setMailSyncStatus('');
                    if (options.mergeWithCurrentList === true) {
                        applyMergedRemoteEmailSync(cacheKey, data, options);
                    } else {
                        applyEmailListResponse(cacheKey, data, options);
                    }
                }
                return data;
            }

            const fetchErrorDetails = data.details || (data.error ? { error: data.error } : {});
            if (options.preserveCurrentListOnError === true) {
                window._lastFetchErrorDetails = fetchErrorDetails;
                if (!options.context || isCurrentMailboxContext(options.context)) {
                    const errorMessage = data.error?.message
                        || (typeof data.error === 'string' ? data.error : '')
                        || '后台同步失败，已保留本地邮件列表';
                    setMailSyncStatus(`后台同步失败：${errorMessage}`);
                    showToast(errorMessage, 'error');
                    showBackgroundMailFetchErrorModal(options.context, fetchErrorDetails);
                }
                return false;
            }

            if (Object.keys(fetchErrorDetails).length > 0) {
                showEmailFetchErrorModal(fetchErrorDetails);
            } else {
                handleApiError(data, '获取邮件失败');
            }
            document.getElementById('emailList').innerHTML = renderEmptyStateMarkup(
                '⚠️',
                '获取邮件失败，<a href="javascript:void(0)" onclick="showEmailFetchErrorModal(window._lastFetchErrorDetails)" style="color:#409eff;text-decoration:underline;">点击查看详情</a>',
                {
                    allowHtml: true,
                    onAction: 'refreshEmails()',
                    actionTitle: '刷新邮件列表'
                }
            );
            const detailEl = document.getElementById('emailDetail');
            if (detailEl && (!Array.isArray(currentEmails) || currentEmails.length === 0)) {
                detailEl.innerHTML = renderEmptyStateMarkup('⚠️', '获取邮件失败，请点击「刷新收件」重试');
            }
            window._lastFetchErrorDetails = fetchErrorDetails;
            return false;
        }

        function startBackgroundRemoteMailboxSync(email, cacheKey) {
            const context = {
                account: email,
                folder: currentFolder
            };
            const syncKey = `${context.account}_${context.folder}`;
            if (backgroundMailboxSyncs.has(syncKey)) {
                return;
            }

            setEmailListLoadingState(true, { background: true });
            const syncPromise = fetchRemoteEmails(email, cacheKey, {
                folder: context.folder,
                method: getRemoteMailboxMethodFallback(),
                context,
                mergeWithCurrentList: true,
                announceNewRows: true,
                preserveCurrentListOnError: true
            }).catch(error => {
                if (isCurrentMailboxContext(context)) {
                    const browserError = buildBrowserMailFetchError(error);
                    const errorMessage = getFetchErrorMessage(error);
                    setMailSyncStatus(`后台同步失败：${errorMessage}`);
                    showToast(errorMessage, 'error');
                    showBackgroundMailFetchErrorModal(context, { browser: browserError });
                }
            }).finally(() => {
                backgroundMailboxSyncs.delete(syncKey);
                if (isCurrentMailboxContext(context)) {
                    setEmailListLoadingState(false);
                }
            });
            backgroundMailboxSyncs.set(syncKey, syncPromise);
        }

        // 加载邮件列表
        async function loadEmails(email, forceRefresh = false) {
            if (typeof clearEmailListFilters === 'function' && email !== currentAccount) { clearEmailListFilters({ rerender: false }); }
            const container = document.getElementById('emailList');

            // 切换账号/刷新时清除选中状态
            selectedEmailIds.clear();
            updateEmailBatchActionBar();
            hideNewMailNotice();
            pendingNewMailSyncs.delete(getPendingNewMailSyncKey(email, currentFolder));
            setMailSyncStatus('');

            const cacheKey = `${email}_${currentFolder}`;
            const cache = !forceRefresh ? getEmailListCacheEntry(email, currentFolder) : null;
            if (cache) {
                applyEmailListCache(cache, { scheduleLoadCheck: false });
                return;
            }

            setEmailListLoadingState(true);
            currentSkip = 0;
            hasMoreEmails = true;
            container.innerHTML = '<div class="loading"><div class="loading-spinner"></div></div>';
            if (!Array.isArray(currentEmails) || currentEmails.length === 0) {
                const detailEl = document.getElementById('emailDetail');
                if (detailEl) {
                    detailEl.innerHTML = `
                        <div class="empty-state">
                            <div class="loading-spinner" style="margin-bottom: 12px;"></div>
                            <div class="empty-state-text">正在同步最新邮件，请稍候...</div>
                        </div>
                    `;
                }
            }
            let startedBackgroundSync = false;

            try {
                if (isNormalMailboxListRequest() && await tryRenderLocalRetainedEmails(email, cacheKey)) {
                    startBackgroundRemoteMailboxSync(email, cacheKey);
                    startedBackgroundSync = true;
                    return;
                }
                await fetchRemoteEmails(email, cacheKey);
            } catch (error) {
                const browserError = buildBrowserMailFetchError(error);
                const errorMessage = getFetchErrorMessage(error);
                setMailSyncStatus('');
                showEmailFetchErrorModal({ browser: browserError });
                container.innerHTML = renderEmptyStateMarkup('⚠️', errorMessage, {
                    onAction: 'refreshEmails()',
                    actionTitle: '刷新邮件列表'
                });
                const detailEl = document.getElementById('emailDetail');
                if (detailEl && (!Array.isArray(currentEmails) || currentEmails.length === 0)) {
                    detailEl.innerHTML = renderEmptyStateMarkup('⚠️', errorMessage);
                }
            } finally {
                if (!startedBackgroundSync) {
                    setEmailListLoadingState(false);
                }
            }
        }

        // 渲染邮件列表
        // Selected email IDs
        let selectedEmailIds = new Set();
        let pendingReadEmailIds = new Set();
        let isBatchSelectMode = false;
        let highlightedNewEmailKeys = new Set();
        const requestedBodyRetentionKeys = new Set();
        const BODY_RETENTION_REQUEST_LIMIT = 5;

        function hideNewMailNotice() {
            const notice = document.getElementById('newMailNotice');
            if (!notice) {
                return;
            }

            notice.hidden = true;
            notice.innerHTML = '';
            notice.dataset.syncKey = '';
            notice.removeAttribute('role');
            notice.removeAttribute('tabindex');
            notice.onclick = null;
            notice.onkeydown = null;
        }

        function getNewMessageIdKeys(newMessageIds, fallbackFolder = currentFolder) {
            return new Set(
                (newMessageIds || [])
                    .map(item => getEmailMessageStableKey(item, fallbackFolder))
                    .filter(Boolean)
            );
        }

        function collectNewlySyncedEmailRows(data, mergeResult, fallbackFolder = currentFolder) {
            const newMessageKeys = getNewMessageIdKeys(data.new_message_ids, fallbackFolder);
            const candidateRows = Array.isArray(data.emails) ? data.emails : [];
            const rows = candidateRows.filter(emailItem => {
                const key = getEmailMessageStableKey(emailItem, fallbackFolder);
                return key && newMessageKeys.has(key);
            });

            if (rows.length > 0) {
                return rows;
            }
            return Number(data.new_count || 0) > 0 ? mergeResult.newEmails : [];
        }

        function showNewMailNotice(newCount, syncKey = getPendingNewMailSyncKey()) {
            const notice = document.getElementById('newMailNotice');
            if (!notice || newCount <= 0) {
                hideNewMailNotice();
                return;
            }

            const acceptPendingSync = () => applyPendingNewMailSync(syncKey);
            notice.hidden = false;
            notice.setAttribute('role', 'button');
            notice.setAttribute('tabindex', '0');
            notice.dataset.syncKey = syncKey;
            notice.onclick = acceptPendingSync;
            notice.onkeydown = event => {
                if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault();
                    acceptPendingSync();
                }
            };
            notice.replaceChildren();
            const message = document.createElement('span');
            message.textContent = `有 ${Number(newCount)} 封新邮件已同步`;
            const hint = document.createElement('span');
            hint.className = 'new-mail-notice__hint';
            hint.textContent = '点击显示';
            notice.append(message, hint);
        }


        function markNewlySyncedEmailRows(rows, fallbackFolder = currentFolder) {
            highlightedNewEmailKeys = new Set();
            rows.forEach(emailItem => {
                const key = getEmailMessageStableKey(emailItem, fallbackFolder);
                if (key) {
                    highlightedNewEmailKeys.add(key);
                }
            });
        }

        function scheduleNewEmailHighlightClear() {
            window.setTimeout(() => {
                highlightedNewEmailKeys = new Set();
                document.querySelectorAll('.email-item.newly-synced').forEach(item => {
                    item.classList.remove('newly-synced');
                });
            }, NEW_EMAIL_HIGHLIGHT_CLEAR_DELAY_MS);
        }

        function announceNewlySyncedEmailRows(data, rows, fallbackFolder = currentFolder, syncKey = getPendingNewMailSyncKey()) {
            const reportedCount = Number(data.new_count || 0);
            const visibleCount = reportedCount > 0 ? reportedCount : rows.length;
            if (visibleCount <= 0) {
                hideNewMailNotice();
                return;
            }

            showNewMailNotice(visibleCount, syncKey);
        }

        function buildBodyRetentionItems(rows, fallbackFolder = currentFolder) {
            const method = getRemoteMailboxMethodFallback();
            return (rows || [])
                .map(emailItem => ({
                    id: String(emailItem?.id || '').trim(),
                    folder: String(emailItem?.folder || fallbackFolder || 'inbox'),
                    id_mode: String(emailItem?.id_mode || '').trim(),
                    method
                }))
                .filter(item => item.id);
        }

        function getUnrequestedBodyRetentionItems(rows, fallbackFolder = currentFolder) {
            const items = buildBodyRetentionItems(rows, fallbackFolder);
            const unrequestedItems = items.filter(item => {
                const key = getEmailMessageStableKey(item, fallbackFolder);
                return key && !requestedBodyRetentionKeys.has(key);
            });
            return unrequestedItems.slice(0, BODY_RETENTION_REQUEST_LIMIT);
        }

        function requestBodyRetentionForNewRows(rows, fallbackFolder = currentFolder) {
            const items = getUnrequestedBodyRetentionItems(rows, fallbackFolder);
            if (!items.length || !currentAccount || isTempEmailGroup || !isNormalMailLocalRetentionEnabled()) {
                return;
            }

            const requestedKeys = items
                .map(item => getEmailMessageStableKey(item, fallbackFolder))
                .filter(Boolean);
            requestedKeys.forEach(key => requestedBodyRetentionKeys.add(key));

            fetch('/api/emails/retain-bodies', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    email: currentAccount,
                    folder: fallbackFolder,
                    method: getRemoteMailboxMethodFallback(),
                    items
                })
            }).then(response => {
                if (!response.ok) {
                    throw new Error(`Retained body request failed with status ${response.status}`);
                }
                return response.json().catch(() => ({ success: true }));
            }).then(data => {
                if (data && data.success === false) {
                    throw new Error(data.error || 'Retained body request failed');
                }
            }).catch(error => {
                requestedKeys.forEach(key => requestedBodyRetentionKeys.delete(key));
                console.warn('Retained mail body background fetch failed:', error);
            });
        }

        function buildEmailDetailRequestUrl(messageId, folder, selectedEmail = {}) {
            const query = new URLSearchParams({
                method: getCurrentEmailRemoteActionMethod(selectedEmail),
                folder
            });
            if (isNormalMailboxListRequest() && isNormalMailLocalRetentionEnabled()) {
                query.set('prefer_local', '1');
            }
            appendEmailIdModeParam(query, selectedEmail);
            return `/api/email/${encodeURIComponent(currentAccount)}/${encodeURIComponent(messageId)}?${query.toString()}`;
        }

        function getRecipientDisplayLabel(emailItem) {
            if (isTempEmailGroup && currentMethod !== 'cloudflare-admin') {
                return '';
            }

            const normalizedCurrentAccount = String(currentAccount || '').trim().toLowerCase();
            const toValue = String(emailItem?.to || '').trim();
            if (!normalizedCurrentAccount || !toValue) {
                return '';
            }

            const recipientCandidates = toValue.match(/[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}/gi) || [];
            const recipients = recipientCandidates.length > 0
                ? recipientCandidates.map(recipient => recipient.trim().toLowerCase())
                : [toValue.toLowerCase()];

            if (recipients.includes(normalizedCurrentAccount)) {
                return '';
            }

            return `to: ${toValue}`;
        }

        function getEmailSourceLabel(emailItem) {
            if (currentMethod === 'cloudflare-admin') {
                return 'Cloudflare';
            }
            if (isTempEmailGroup || currentFolder !== 'all' || !emailItem?.folder) {
                return '';
            }
            return getFolderDisplayName(emailItem?.folder);
        }

        function formatAttachmentSize(size) {
            const numericSize = Number(size) || 0;
            if (numericSize < 1024) {
                return `${numericSize} B`;
            }
            if (numericSize < 1024 * 1024) {
                return `${(numericSize / 1024).toFixed(1).replace(/\.0$/, '')} KB`;
            }
            return `${(numericSize / (1024 * 1024)).toFixed(1).replace(/\.0$/, '')} MB`;
        }

        function appendEmailIdModeParam(query, email) {
            const idMode = String(email?.id_mode || email?.idMode || '').trim().toLowerCase();
            if (idMode) {
                query.set('id_mode', idMode);
            }
        }

        function buildAttachmentDownloadUrl(email, attachment) {
            const query = new URLSearchParams();
            query.set('method', getCurrentEmailRemoteActionMethod(email));
            query.set('folder', email?.folder || currentFolder || 'inbox');
            appendEmailIdModeParam(query, email);
            return `/api/email/${encodeURIComponent(currentAccount)}/${encodeURIComponent(email.id)}/attachments/${encodeURIComponent(attachment.id)}?${query.toString()}`;
        }

        function buildAllAttachmentsDownloadUrl(email) {
            const query = new URLSearchParams();
            query.set('method', getCurrentEmailRemoteActionMethod(email));
            query.set('folder', email?.folder || currentFolder || 'inbox');
            appendEmailIdModeParam(query, email);
            return `/api/email/${encodeURIComponent(currentAccount)}/${encodeURIComponent(email.id)}/attachments/download-all?${query.toString()}`;
        }

        function parseDownloadFilename(response, fallbackFilename) {
            const disposition = response.headers.get('content-disposition') || '';
            const encodedMatch = disposition.match(/filename\*=UTF-8''([^;]+)/i);
            if (encodedMatch) {
                try {
                    return decodeURIComponent(encodedMatch[1].trim().replace(/^"|"$/g, '')) || fallbackFilename;
                } catch (error) {
                    return fallbackFilename;
                }
            }

            const filenameMatch = disposition.match(/filename="?([^";]+)"?/i);
            return filenameMatch ? filenameMatch[1] : fallbackFilename;
        }

        function triggerAttachmentDownload(blob, filename) {
            const url = window.URL.createObjectURL(blob);
            const link = document.createElement('a');
            link.href = url;
            link.download = filename || 'attachment';
            link.style.display = 'none';
            document.body.appendChild(link);
            link.click();
            link.remove();
            window.setTimeout(() => window.URL.revokeObjectURL(url), 1000);
        }

        function setAttachmentDownloadState(link, isDownloading) {
            link.dataset.downloading = isDownloading ? 'true' : 'false';
            link.classList.toggle('is-downloading', isDownloading);
            link.setAttribute('aria-busy', isDownloading ? 'true' : 'false');

            if (link.classList.contains('email-attachments__download-all')) {
                if (!link.dataset.defaultLabel) {
                    link.dataset.defaultLabel = link.textContent.trim() || '全部下载';
                }
                link.textContent = isDownloading ? '打包中...' : link.dataset.defaultLabel;
                return;
            }

            const action = link.querySelector('.email-attachment-item__action');
            if (action) {
                action.textContent = isDownloading ? '下载中...' : '下载';
            }
        }

        async function downloadEmailAttachmentFile(event, link) {
            event.preventDefault();
            if (!link || link.dataset.downloading === 'true') {
                return;
            }

            const isDownloadAll = link.classList.contains('email-attachments__download-all');
            const fallbackFilename = link.getAttribute('download') || (isDownloadAll ? 'attachments.zip' : 'attachment');
            const pendingMessage = isDownloadAll ? '正在打包附件...' : '正在下载附件...';
            const failureMessage = isDownloadAll ? '全部附件下载失败' : '附件下载失败';
            const successMessage = isDownloadAll ? '附件已打包，下载已开始' : '附件下载已开始';

            setAttachmentDownloadState(link, true);
            showToast(pendingMessage, 'info');

            try {
                const response = await fetch(link.href, {
                    method: 'GET',
                    cache: 'no-store',
                    credentials: 'same-origin'
                });
                const contentType = response.headers.get('content-type') || '';
                const disposition = response.headers.get('content-disposition') || '';
                const isFileResponse = /attachment/i.test(disposition);

                if (!response.ok || (!isFileResponse && contentType.includes('application/json'))) {
                    const data = contentType.includes('application/json')
                        ? await response.json().catch(() => null)
                        : null;
                    if (data) {
                        handleApiError(data, failureMessage);
                    } else {
                        showToast(`${failureMessage}（HTTP ${response.status}）`, 'error');
                    }
                    return;
                }

                const blob = await response.blob();
                triggerAttachmentDownload(blob, parseDownloadFilename(response, fallbackFilename));
                showToast(successMessage, 'success');
            } catch (error) {
                showToast(`${failureMessage}，请检查网络后重试`, 'error');
            } finally {
                setAttachmentDownloadState(link, false);
            }
        }

        function renderAttachmentSection(email) {
            const attachments = Array.isArray(email?.attachments) ? email.attachments : [];
            if (attachments.length === 0) {
                return '';
            }

            return `
                <section class="email-attachments" aria-label="邮件附件">
                    <div class="email-attachments__header">
                        <div class="email-attachments__summary">
                            <div class="email-attachments__title">附件</div>
                            <div class="email-attachments__count">${attachments.length} 个</div>
                        </div>
                        ${attachments.length > 1 ? `
                            <a class="email-attachments__download-all"
                               href="${buildAllAttachmentsDownloadUrl(email)}"
                               download="attachments.zip"
                               onclick="downloadEmailAttachmentFile(event, this)">全部下载</a>
                        ` : ''}
                    </div>
                    <div class="email-attachments__list">
                        ${attachments.map(attachment => `
                            <a class="email-attachment-item"
                               href="${buildAttachmentDownloadUrl(email, attachment)}"
                               download="${escapeHtml(attachment.name || 'attachment')}"
                               onclick="downloadEmailAttachmentFile(event, this)">
                                <span class="email-attachment-item__icon" aria-hidden="true">📎</span>
                                <span class="email-attachment-item__content">
                                    <span class="email-attachment-item__name">${escapeHtml(attachment.name || 'attachment')}</span>
                                    <span class="email-attachment-item__meta">
                                        ${attachment.is_inline ? '<span class="email-attachment-item__badge">内联</span>' : ''}
                                        <span>${formatAttachmentSize(attachment.size)}</span>
                                        <span>${escapeHtml(attachment.content_type || 'application/octet-stream')}</span>
                                    </span>
                                </span>
                                <span class="email-attachment-item__action">下载</span>
                            </a>
                        `).join('')}
                    </div>
                </section>
            `;
        }

        let emailListSearchQuery = '';
        let emailListUnreadOnly = false;

        function getFilteredEmailList(emails) {
            const list = Array.isArray(emails) ? emails : [];
            const query = String(emailListSearchQuery || '').trim().toLowerCase();
            if (!emailListUnreadOnly && !query) {
                return list;
            }
            return list.filter(email => {
                if (emailListUnreadOnly && email.is_read !== false) {
                    return false;
                }
                if (!query) return true;
                const otp = typeof extractVerificationCode === 'function'
                    ? extractVerificationCode(email.subject, email.body_preview)
                    : '';
                const haystack = `${email.subject || ''} ${email.from || ''} ${email.to || ''} ${email.body_preview || ''} ${otp}`.toLowerCase();
                return haystack.includes(query);
            });
        }

        function syncEmailListFilterControls() {
            const clearBtn = document.getElementById('emailListFilterClearBtn');
            const unreadBtn = document.getElementById('emailUnreadFilterBtn');
            if (clearBtn) {
                clearBtn.hidden = !emailListSearchQuery && !emailListUnreadOnly;
            }
            if (unreadBtn) {
                unreadBtn.classList.toggle('is-active', emailListUnreadOnly);
                unreadBtn.setAttribute('aria-pressed', emailListUnreadOnly ? 'true' : 'false');
            }
        }

        function handleEmailListFilterChange() {
            const input = document.getElementById('emailListSearchInput');
            emailListSearchQuery = input ? input.value : '';
            syncEmailListFilterControls();
            renderEmailList(currentEmails);
        }

        function toggleEmailUnreadFilter() {
            emailListUnreadOnly = !emailListUnreadOnly;
            syncEmailListFilterControls();
            renderEmailList(currentEmails);
        }

        function clearEmailListFilters({ rerender = true } = {}) {
            emailListSearchQuery = '';
            emailListUnreadOnly = false;
            const input = document.getElementById('emailListSearchInput');
            if (input) input.value = '';
            syncEmailListFilterControls();
            if (rerender) {
                renderEmailList(currentEmails);
            }
        }

        window.handleEmailListFilterChange = handleEmailListFilterChange;
        window.toggleEmailUnreadFilter = toggleEmailUnreadFilter;
        window.clearEmailListFilters = clearEmailListFilters;

        let isFullEmailListDrawerOpen = false;
        let passportVerifyInFlight = false;

        function findCurrentAccountRecord() {
            if (!currentAccount || isTempEmailGroup) {
                return null;
            }
            const target = String(currentAccount).trim().toLowerCase();
            if (Array.isArray(currentAccountListSource)) {
                const direct = currentAccountListSource.find(acc => String(acc?.email || '').trim().toLowerCase() === target);
                if (direct) return direct;
            }
            if (accountsCache && typeof accountsCache === 'object') {
                for (const entry of Object.values(accountsCache)) {
                    const list = Array.isArray(entry) ? entry : [];
                    const found = list.find(acc => String(acc?.email || '').trim().toLowerCase() === target);
                    if (found) return found;
                }
            }
            return null;
        }

        function renderSelectedAccountPassportBar() {
            const bar = document.getElementById('selectedAccountPassportBar');
            const emailEl = document.getElementById('passportAccountEmail');
            const verifyBtn = document.getElementById('passportQuickVerifyBtn');
            const tagsWrap = document.getElementById('passportQuickTagsWrap');
            if (!bar || !emailEl) {
                return;
            }

            if (!currentAccount) {
                bar.hidden = true;
                return;
            }

            bar.hidden = false;
            const isCfGlobal = currentMethod === 'cloudflare-admin';
            const displayEmail = isCfGlobal
                ? `Cloudflare所有邮件 · ${typeof currentCloudflareGlobalChannelName !== 'undefined' && currentCloudflareGlobalChannelName ? currentCloudflareGlobalChannelName : (typeof currentCloudflareGlobalChannelId !== 'undefined' ? currentCloudflareGlobalChannelId : '')}`
                : (isTempEmailGroup ? `${currentAccount} (临时)` : currentAccount);
            emailEl.textContent = displayEmail;
            emailEl.title = displayEmail;

            const accountRecord = findCurrentAccountRecord();
            if (verifyBtn) {
                verifyBtn.hidden = Boolean(isTempEmailGroup || isCfGlobal || !accountRecord?.id);
                if (!passportVerifyInFlight) {
                    verifyBtn.disabled = false;
                    verifyBtn.textContent = '单号验活';
                }
            }

            if (!tagsWrap) {
                return;
            }

            if (isTempEmailGroup || isCfGlobal || !accountRecord?.id) {
                tagsWrap.innerHTML = '';
                return;
            }

            const boundTags = Array.isArray(accountRecord.tags) ? accountRecord.tags : [];
            const boundIdSet = new Set(boundTags.map(tag => Number(tag.id)));
            const globalTags = (typeof allTags !== 'undefined' && Array.isArray(allTags)) ? allTags : [];

            const orderedTags = [
                ...boundTags,
                ...globalTags.filter(tag => !boundIdSet.has(Number(tag.id)))
            ].slice(0, 4);

            const pillsHtml = orderedTags.map(tag => {
                const isBound = boundIdSet.has(Number(tag.id));
                const dotColor = typeof sanitizeColor === 'function' ? sanitizeColor(tag.color, '#10b981') : '#10b981';
                return `
                    <button type="button"
                        class="passport-tag-pill ${isBound ? 'is-bound' : ''}"
                        style="--passport-tag-color: ${escapeHtml(dotColor)}"
                        onclick="togglePassportQuickTag(${Number(accountRecord.id)}, ${Number(tag.id)}, ${isBound ? 'true' : 'false'})"
                        title="${isBound ? `点击移除标签「${escapeHtml(tag.name)}」` : `点击一键绑定标签「${escapeHtml(tag.name)}」`}">
                        ${isBound ? `<span class="passport-tag-check" aria-hidden="true">✓</span><span>${escapeHtml(tag.name)}</span>` : `<span>+ ${escapeHtml(tag.name)}</span>`}
                    </button>
                `;
            }).join('');

            const moreLabel = globalTags.length > orderedTags.length
                ? `标签 (${globalTags.length})`
                : '+ 管理标签';

            tagsWrap.innerHTML = `
                <span class="passport-tags-label">快捷标签：</span>
                ${pillsHtml}
                <button type="button" class="passport-tag-pill passport-tag-pill--manage" onclick="showTagManagementModal()" title="打开标签管理">
                    ${escapeHtml(moreLabel)}
                </button>
            `;
        }

        function copySelectedPassportEmail() {
            if (!currentAccount || currentMethod === 'cloudflare-admin') {
                return;
            }
            copyEmail(currentAccount);
        }

        async function togglePassportQuickTag(accountId, tagId, currentlyBound) {
            if (!accountId || !tagId) return;
            const action = currentlyBound ? 'remove' : 'add';
            try {
                const response = await fetch('/api/accounts/tags', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        account_ids: [Number(accountId)],
                        tag_id: Number(tagId),
                        action
                    })
                });
                const data = await response.json();
                if (!response.ok || !data.success) {
                    handleApiError(data, currentlyBound ? '移除标签失败' : '添加标签失败');
                    return;
                }
                const record = findCurrentAccountRecord();
                if (record) {
                    const currentList = Array.isArray(record.tags) ? [...record.tags] : [];
                    if (currentlyBound) {
                        record.tags = currentList.filter(t => Number(t.id) !== Number(tagId));
                    } else {
                        const matched = (typeof allTags !== 'undefined' && Array.isArray(allTags))
                            ? allTags.find(t => Number(t.id) === Number(tagId))
                            : null;
                        if (matched && !currentList.some(t => Number(t.id) === Number(tagId))) {
                            record.tags = [...currentList, matched];
                        }
                    }
                }
                renderSelectedAccountPassportBar();
                if (typeof invalidateAccountCaches === 'function') {
                    invalidateAccountCaches();
                }
                if (typeof refreshVisibleAccountList === 'function') {
                    void refreshVisibleAccountList(true);
                }
                showToast(currentlyBound ? '已移除标签' : '已绑定标签', 'success');
            } catch (error) {
                showToast(currentlyBound ? '移除标签失败' : '绑定标签失败', 'error');
            }
        }

        async function quickVerifySelectedPassportAccount() {
            if (passportVerifyInFlight) return;
            const record = findCurrentAccountRecord();
            if (!record?.id) {
                showToast('当前账号不支持单号验活', 'warning');
                return;
            }
            const verifyBtn = document.getElementById('passportQuickVerifyBtn');
            passportVerifyInFlight = true;
            if (verifyBtn) {
                verifyBtn.disabled = true;
                verifyBtn.textContent = '验活中...';
            }
            try {
                const response = await fetch('/api/accounts/verify-selected', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ account_ids: [Number(record.id)], probe_imap: true })
                });
                const created = await response.json();
                if (!created.success || !created.status_url) {
                    handleApiError(created, '单号验活启动失败');
                    return;
                }
                for (let attempt = 0; attempt < 75; attempt += 1) {
                    await new Promise(resolve => setTimeout(resolve, 450));
                    const statusResp = await fetch(created.status_url);
                    const statusData = await statusResp.json();
                    if (!statusData.success) {
                        handleApiError(statusData, '读取验活结果失败');
                        return;
                    }
                    if (['completed', 'stopped', 'failed'].includes(statusData.status)) {
                        const item = Array.isArray(statusData.results) ? statusData.results[0] : null;
                        const okStatuses = ['both_ok', 'graph_ok', 'imap_ok', 'oauth_ok', 'imap_password_ok', 'pop3_password_ok'];
                        const isOk = item && okStatuses.includes(item.verify_status);
                        showToast(
                            isOk ? '单号验活通过：收件链路有效' : `单号验活未通过${item?.verify_error ? `：${item.verify_error}` : ''}`,
                            isOk ? 'success' : 'warning'
                        );
                        if (typeof invalidateAccountCaches === 'function') {
                            invalidateAccountCaches();
                        }
                        if (typeof refreshVisibleAccountList === 'function') {
                            await refreshVisibleAccountList(true);
                        }
                        return;
                    }
                }
                showToast('验活仍在后台执行，请稍后刷新查看状态', 'info');
            } catch (error) {
                showToast('单号验活失败，请检查网络', 'error');
            } finally {
                passportVerifyInFlight = false;
                if (verifyBtn) {
                    verifyBtn.disabled = false;
                    verifyBtn.textContent = '单号验活';
                }
            }
        }

        function extractSenderShortName(rawFrom) {
            const text = String(rawFrom || '').trim();
            if (!text) return '未知发件人';
            const angleMatch = text.match(/^"?([^"<]+)"?\s*<[^>]+>$/);
            if (angleMatch && angleMatch[1].trim()) {
                return angleMatch[1].trim();
            }
            return text.replace(/^<|>$/g, '').trim();
        }

        function syncFullEmailListDrawerUI() {
            const panel = document.getElementById('emailListPanel');
            const toggleBtn = document.getElementById('toggleFullEmailListBtn');
            const folderHintEl = document.getElementById('emailFilmstripFolderHint');
            const forceOpen = Boolean(selectedEmailIds.size > 0 || currentMethod === 'cloudflare-admin' || emailListSearchQuery || emailListUnreadOnly);
            const effectiveOpen = isFullEmailListDrawerOpen || forceOpen;

            if (panel) {
                panel.classList.toggle('is-drawer-open', effectiveOpen);
            }
            if (toggleBtn) {
                toggleBtn.classList.toggle('is-active', effectiveOpen);
                toggleBtn.setAttribute('aria-expanded', effectiveOpen ? 'true' : 'false');
            }
            if (folderHintEl) {
                const folderName = isTempEmailGroup
                    ? '完整列表'
                    : (currentFolder === 'all' ? '收件箱 / 垃圾箱' : getFolderDisplayName(currentFolder));
                folderHintEl.textContent = `${folderName} ${effectiveOpen ? '▴' : '▾'}`;
            }
        }

        function toggleFullEmailListDrawer(event) {
            event?.stopPropagation();
            isFullEmailListDrawerOpen = !isFullEmailListDrawerOpen;
            syncFullEmailListDrawerUI();
            if (isFullEmailListDrawerOpen) {
                scheduleEmailListLoadCheck(60);
            }
        }

        function openEmailFromFilmstrip(emailId, index) {
            if (currentMethod === 'cloudflare-admin') {
                getCloudflareGlobalMessageDetail(emailId, index);
            } else if (isTempEmailGroup) {
                getTempEmailDetail(emailId, index);
            } else {
                selectEmail(emailId, index);
            }
        }

        function renderEmailFilmstrip(sourceEmails = currentEmails, filteredEmails = null, options = {}) {
            const bar = document.getElementById('emailFilmstripBar');
            const grid = document.getElementById('emailFilmstripGrid');
            const countEl = document.getElementById('emailFilmstripTotalCount');
            if (!bar || !grid) {
                return;
            }

            if (!currentAccount) {
                bar.hidden = true;
                syncFullEmailListDrawerUI();
                return;
            }

            bar.hidden = false;
            const totalList = Array.isArray(sourceEmails) ? sourceEmails : [];
            const displayList = Array.isArray(filteredEmails) ? filteredEmails : getFilteredEmailList(totalList);
            const isBusy = options.loading === true
                || isEmailListLoading
                || Boolean(document.querySelector('.refresh-btn')?.classList.contains('spinning'));

            if (countEl) {
                countEl.textContent = (!totalList.length && isBusy)
                    ? '同步中...'
                    : `全部 ${totalList.length}${hasMoreEmails && totalList.length > 0 ? '+' : ''} 封`;
            }
            syncFullEmailListDrawerUI();

            if (!totalList.length) {
                if (isBusy) {
                    grid.innerHTML = `
                        <div class="email-filmstrip-empty is-loading">
                            <span class="email-filmstrip-spinner" aria-hidden="true"></span>
                            <span>正在同步最新 30 封邮件...</span>
                        </div>
                    `;
                    return;
                }
                grid.innerHTML = `
                    <div class="email-filmstrip-empty">
                        <span>${isTempEmailGroup ? '暂无邮件 · 点击「刷新收件」拉取' : `${getFolderDisplayName(currentFolder)}暂无邮件`}</span>
                    </div>
                `;
                return;
            }

            const topThree = (displayList.length ? displayList : totalList).slice(0, 3);
            grid.innerHTML = topThree.map(email => {
                const sourceIdx = Math.max(0, totalList.indexOf(email));
                const isActive = String(currentEmailId || '') === String(email.id || '');
                const sender = extractSenderShortName(email.from);
                const dateLabel = formatDate(email.date);
                const otpCode = typeof extractVerificationCode === 'function'
                    ? extractVerificationCode(email.subject, email.body_preview)
                    : '';
                const summary = email.subject || (email.body_preview || '').trim() || '无主题';
                return `
                    <button type="button"
                        class="thread-lens ${isActive ? 'is-active' : ''} ${email.is_read === false ? 'is-unread' : ''}"
                        data-filmstrip-email-id="${escapeHtml(String(email.id || ''))}"
                        onclick="openEmailFromFilmstrip('${escapeJs(String(email.id || ''))}', ${sourceIdx})"
                        title="${escapeHtml(`${sender} · ${summary}`)}">
                        <div class="thread-lens__top">
                            <span class="thread-lens__sender">
                                ${email.is_read === false ? '<span class="thread-lens__dot" aria-hidden="true"></span>' : ''}
                                <span>${escapeHtml(sender)}</span>
                            </span>
                            <span class="thread-lens__time">${escapeHtml(dateLabel)}</span>
                        </div>
                        <div class="thread-lens__subject">
                            <span class="thread-lens__subject-text">${escapeHtml(summary)}</span>
                            ${otpCode ? `<span class="thread-lens__otp">${escapeHtml(otpCode)}</span>` : ''}
                        </div>
                    </button>
                `;
            }).join('');
        }

        function maybeAutoOpenFirstDesktopEmail() {
            if (typeof isMobileLayout === 'function' && isMobileLayout()) {
                return;
            }
            if (!currentAccount || currentEmailId || !Array.isArray(currentEmails) || currentEmails.length === 0) {
                return;
            }
            const firstEmail = currentEmails[0];
            if (!firstEmail || !firstEmail.id) {
                return;
            }
            if (currentMethod === 'cloudflare-admin') {
                getCloudflareGlobalMessageDetail(firstEmail.id, 0);
            } else if (isTempEmailGroup) {
                getTempEmailDetail(firstEmail.id, 0);
            } else {
                selectEmail(firstEmail.id, 0);
            }
        }

        function clearEmailOtpBannerSlot() {
            const slot = document.getElementById('emailOtpBannerSlot');
            if (!slot) return;
            slot.innerHTML = '';
            slot.hidden = true;
        }
        window.clearEmailOtpBannerSlot = clearEmailOtpBannerSlot;

        window.renderSelectedAccountPassportBar = renderSelectedAccountPassportBar;
        window.copySelectedPassportEmail = copySelectedPassportEmail;
        window.togglePassportQuickTag = togglePassportQuickTag;
        window.quickVerifySelectedPassportAccount = quickVerifySelectedPassportAccount;
        window.toggleFullEmailListDrawer = toggleFullEmailListDrawer;
        window.openEmailFromFilmstrip = openEmailFromFilmstrip;
        window.renderEmailFilmstrip = renderEmailFilmstrip;
        window.maybeAutoOpenFirstDesktopEmail = maybeAutoOpenFirstDesktopEmail;

        function renderEmailList(emails) {
            const container = document.getElementById('emailList');
            const sourceEmails = Array.isArray(emails) ? emails : [];
            const filteredEmails = getFilteredEmailList(sourceEmails);
            syncEmailListFilterControls();

            if (currentAccount && !String(currentAccount).startsWith('__') && typeof extractVerificationCode === 'function' && typeof setAccountLatestOtp === 'function') {
                let latestOtp = '';
                for (const item of sourceEmails) {
                    const candidate = extractVerificationCode(item?.subject, item?.body_preview || item?.body || '');
                    if (candidate) {
                        latestOtp = candidate;
                        break;
                    }
                }
                if (latestOtp) {
                    setAccountLatestOtp(currentAccount, latestOtp);
                }
            }

            renderSelectedAccountPassportBar();
            renderEmailFilmstrip(sourceEmails, filteredEmails);

            if (sourceEmails.length === 0) {
                const emptyStateText = isTempEmailGroup
                    ? '暂无邮件'
                    : `${getFolderDisplayName(currentFolder)}为空`;
                const emptyPrefix = currentMethod === 'cloudflare-admin' && typeof renderCloudflareGlobalFilterBar === 'function'
                    ? renderCloudflareGlobalFilterBar()
                    : '';
                container.innerHTML = emptyPrefix + renderEmptyStateMarkup('📭', emptyStateText, {
                    onAction: 'refreshEmails()',
                    actionTitle: '刷新邮件列表'
                });
                selectedEmailIds.clear();
                currentEmailId = null;
                updateEmailBatchActionBar();
                if (!isEmailListLoading) {
                    const detailEl = document.getElementById('emailDetail');
                    if (detailEl) {
                        detailEl.innerHTML = renderEmptyStateMarkup('📭', emptyStateText);
                    }
                }
                return;
            }

            bindEmailListDelegatedEvents();
            const listPrefix = currentMethod === 'cloudflare-admin' && typeof renderCloudflareGlobalFilterBar === 'function'
                ? renderCloudflareGlobalFilterBar()
                : '';

            if (filteredEmails.length === 0) {
                container.innerHTML = listPrefix + `
                    <div class="empty-state">
                        <div class="empty-state-text">没有匹配的邮件</div>
                        <button type="button" class="empty-state-refresh-btn" onclick="clearEmailListFilters()">清除筛选条件</button>
                    </div>
                `;
                updateEmailBatchActionBar();
                return;
            }

            container.innerHTML = listPrefix + filteredEmails.map((email) => {
                const index = Math.max(0, sourceEmails.indexOf(email));
                const isChecked = selectedEmailIds.has(email.id);
                const isActive = currentEmailId === email.id;
                const recipientDisplayLabel = getRecipientDisplayLabel(email);
                const sourceLabel = getEmailSourceLabel(email);
                const hasAttachments = Boolean(email.has_attachments);
                const isNewlySynced = highlightedNewEmailKeys.has(getEmailMessageStableKey(email));
                const otpCode = typeof extractVerificationCode === 'function'
                    ? extractVerificationCode(email.subject, email.body_preview)
                    : '';
                const safeId = escapeHtml(String(email.id || ''));
                return `
                <div class="email-item ${email.is_read === false ? 'unread' : ''} ${isActive ? 'active' : ''} ${isNewlySynced ? 'newly-synced' : ''}"
                     data-email-id="${escapeHtml(String(email.id || ''))}"
                     data-email-index="${index}">
                    <div class="email-checkbox-wrapper" data-email-id="${safeId}">
                        <input type="checkbox" class="email-checkbox" ${isChecked ? 'checked' : ''} style="pointer-events: none;">
                    </div>
                    <div class="email-body">
                        <div class="email-top-row">
                            <div class="email-top-main">
                                ${email.is_read === false ? '<span class="email-unread-dot" title="未读" aria-label="未读"></span>' : ''}
                                <div class="email-sender-block">
                                    <div class="email-from" title="${escapeHtml(email.from || '未知发件人')}">${escapeHtml(email.from || '未知发件人')}</div>
                                    ${recipientDisplayLabel ? `<div class="email-recipient" title="${escapeHtml(recipientDisplayLabel)}">${escapeHtml(recipientDisplayLabel)}</div>` : ''}
                                </div>
                                ${hasAttachments ? '<span class="email-attachment-indicator" title="含附件" aria-label="含附件">📎</span>' : ''}
                                ${sourceLabel ? `<span class="email-folder-badge email-folder-badge--${escapeHtml(String(email.folder || '').toLowerCase())}">${escapeHtml(sourceLabel)}</span>` : ''}
                            </div>
                            <div class="email-date">${escapeHtml(formatDate(email.date))}</div>
                        </div>
                        <div class="email-subject">${escapeHtml(email.subject || '无主题')}</div>
                        <div class="email-preview">${escapeHtml((email.body_preview || '').trim() || '暂无预览内容')}</div>
                        ${otpCode ? `
                        <div class="email-otp-row">
                            <button type="button" class="email-otp-pill" data-otp-code="${escapeHtml(otpCode)}" title="点击复制验证码 ${escapeHtml(otpCode)}">
                                <span>验证码</span>
                                <code>${escapeHtml(otpCode)}</code>
                            </button>
                        </div>
                        ` : ''}
                    </div>
                    <div class="email-hover-actions">
                        ${email.is_read === false && !isTempEmailGroup ? `
                        <button type="button" class="email-hover-btn" data-email-quick-action="markRead" data-email-id="${safeId}" title="标为已读" aria-label="标为已读">
                            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg>
                        </button>
                        ` : ''}
                        <button type="button" class="email-hover-btn email-hover-btn--danger" data-email-quick-action="delete" data-email-id="${safeId}" title="删除邮件" aria-label="删除邮件">
                            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg>
                        </button>
                    </div>
                </div>
            `}).join('');

            updateEmailBatchActionBar();
            scheduleTopEmailsDetailPrefetch(filteredEmails);
        }

        function handleEmailListClick(event) {
            const otpBtn = event.target.closest('.email-otp-pill[data-otp-code]');
            if (otpBtn) {
                event.stopPropagation();
                if (typeof copyVerificationCode === 'function') {
                    copyVerificationCode(otpBtn.dataset.otpCode, event);
                }
                return;
            }

            const quickActionBtn = event.target.closest('[data-email-quick-action]');
            if (quickActionBtn) {
                event.stopPropagation();
                const action = quickActionBtn.dataset.emailQuickAction;
                const targetId = quickActionBtn.dataset.emailId || '';
                const targetEmail = currentEmails.find(item => String(item.id) === String(targetId));
                if (!targetEmail) return;
                const targetFolder = currentFolder === 'all' ? (targetEmail.folder || 'inbox') : currentFolder;
                if (action === 'markRead') {
                    void requestMarkEmailsAsRead([{
                        id: targetEmail.id,
                        folder: targetFolder,
                        id_mode: targetEmail.id_mode || ''
                    }]);
                } else if (action === 'delete') {
                    if (isTempEmailGroup) {
                        selectEmail(targetEmail.id, currentEmails.indexOf(targetEmail));
                    } else {
                        void (async () => {
                            const ok = await showConfirmModal('确定要删除这封邮件吗？', { title: '删除邮件', confirmText: '删除', danger: true });
                            if (!ok) return;
                            await deleteEmails([{
                                id: targetEmail.id,
                                folder: targetFolder,
                                id_mode: targetEmail.id_mode || ''
                            }]);
                        })();
                    }
                }
                return;
            }

            const checkboxWrapper = event.target.closest('.email-checkbox-wrapper[data-email-id]');
            if (checkboxWrapper) {
                event.stopPropagation();
                toggleEmailSelection(checkboxWrapper.dataset.emailId);
                return;
            }

            const emailItem = event.target.closest('.email-item[data-email-id]');
            if (!emailItem || !emailItem.parentElement?.contains(event.target)) {
                return;
            }

            const emailId = emailItem.dataset.emailId || '';
            const emailIndex = Number(emailItem.dataset.emailIndex || 0);
            if (currentMethod === 'cloudflare-admin') {
                getCloudflareGlobalMessageDetail(emailId, emailIndex);
            } else if (isTempEmailGroup) {
                getTempEmailDetail(emailId, emailIndex);
            } else {
                selectEmail(emailId, emailIndex);
            }
        }

        function bindEmailListDelegatedEvents() {
            const container = document.getElementById('emailList');
            if (!container || container.dataset.emailListClickBound === 'true') {
                return;
            }
            container.dataset.emailListClickBound = 'true';
            container.addEventListener('click', handleEmailListClick);
            container.addEventListener('pointerenter', handleEmailListPointerOver, true);
        }

        function getSelectedEmailItems() {
            const selectedIds = new Set(Array.from(selectedEmailIds).map(id => String(id)));
            if (!selectedIds.size) {
                return [];
            }

            return currentEmails.filter(email => selectedIds.has(String(email.id)));
        }

        function applyEmailReadState(updatedIds, isRead = true) {
            const normalizedIds = new Set((updatedIds || []).map(id => String(id)).filter(Boolean));
            if (!normalizedIds.size) {
                return;
            }

            const applyToEmailList = (emails) => {
                if (!Array.isArray(emails)) {
                    return;
                }

                emails.forEach(email => {
                    if (normalizedIds.has(String(email.id))) {
                        email.is_read = isRead;
                    }
                });
            };

            applyToEmailList(currentEmails);

            const cachePrefix = `${currentAccount || ''}_`;
            Object.entries(emailListCache).forEach(([cacheKey, cacheValue]) => {
                if (!cacheKey.startsWith(cachePrefix)) {
                    return;
                }
                applyToEmailList(cacheValue?.emails);
            });

            if (currentEmailDetail && normalizedIds.has(String(currentEmailDetail.id))) {
                currentEmailDetail.is_read = isRead;
            }

            if (emailDetailCache.size > 0) {
                emailDetailCache.forEach((cachedDetail) => {
                    if (cachedDetail && normalizedIds.has(String(cachedDetail.id))) {
                        cachedDetail.is_read = isRead;
                    }
                });
            }
        }

        async function requestMarkEmailsAsRead(items, { silent = false } = {}) {
            const normalizedItems = (items || [])
                .map(item => {
                    if (!item?.id) {
                        return null;
                    }
                    return {
                        id: String(item.id),
                        folder: String(item.folder || currentFolder || 'inbox'),
                        id_mode: String(item.id_mode || '')
                    };
                })
                .filter(Boolean)
                .filter(item => !pendingReadEmailIds.has(item.id));

            if (!normalizedItems.length) {
                return {
                    success: true,
                    success_count: 0,
                    failed_count: 0,
                    updated_ids: [],
                    errors: []
                };
            }

            normalizedItems.forEach(item => pendingReadEmailIds.add(item.id));

            try {
                const response = await fetch('/api/emails/mark-read', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        email: currentAccount,
                        method: getRemoteMailboxMethodFallback(),
                        folder: currentFolder,
                        items: normalizedItems
                    })
                });
                const result = await response.json();
                const updatedIds = Array.isArray(result.updated_ids) ? result.updated_ids : [];

                if (updatedIds.length > 0) {
                    applyEmailReadState(updatedIds, true);
                    renderEmailList(currentEmails);
                }

                if (!silent) {
                    if (result.success_count > 0 && result.failed_count === 0) {
                        showToast(`已将 ${result.success_count} 封邮件设为已读`);
                    } else if (result.success_count > 0) {
                        showToast(`已设为已读 ${result.success_count} 封，失败 ${result.failed_count} 封`, 'warning');
                    } else {
                        handleApiError(result, '设为已读失败');
                    }
                }

                if (result.failed_count > 0 && Array.isArray(result.errors) && result.errors.length > 0) {
                    console.warn('Mark read errors:', result.errors);
                }

                return result;
            } catch (error) {
                if (!silent) {
                    showToast('设为已读失败，请检查网络后重试', 'error');
                }
                return {
                    success: false,
                    success_count: 0,
                    failed_count: normalizedItems.length,
                    updated_ids: [],
                    errors: [error]
                };
            } finally {
                normalizedItems.forEach(item => pendingReadEmailIds.delete(item.id));
            }
        }

        function toggleEmailSelection(emailId) {
            if (selectedEmailIds.has(emailId)) {
                selectedEmailIds.delete(emailId);
            } else {
                selectedEmailIds.add(emailId);
            }

            // Re-render to update checkbox UI (or efficiently update DOM)
            // For simplicity, we just find the checkbox and update it
            // implementation below is cheap
            renderEmailList(currentEmails);
        }

        function updateEmailBatchActionBar() {
            const bar = document.getElementById('emailBatchActionBar');
            const selectAllBtn = document.getElementById('emailSelectAllBtn');
            const markReadBtn = document.getElementById('batchMarkReadBtn');
            const panel = document.getElementById('emailListPanel');
            const selectedEmails = getSelectedEmailItems();
            const unreadSelectedCount = selectedEmails.filter(email => email.is_read === false).length;
            const isPop3Account = String(currentAccountType || '').toLowerCase() === 'pop3';
            if (markReadBtn) {
                markReadBtn.style.display = isPop3Account ? 'none' : '';
            }
            if (isTempEmailGroup) {
                bar.style.display = 'none';
                panel?.classList.remove('batch-toolbar-active');
                if (markReadBtn) {
                    markReadBtn.disabled = false;
                    markReadBtn.dataset.loading = 'false';
                    markReadBtn.textContent = '设为已读';
                    markReadBtn.title = '';
                }
                return;
            }
            if (selectedEmailIds.size > 0) {
                bar.style.display = 'flex';
                panel?.classList.add('batch-toolbar-active');
                document.getElementById('emailSelectedCount').textContent = `已选 ${selectedEmailIds.size} 项`;
                if (selectAllBtn) {
                    selectAllBtn.textContent = currentEmails.length > 0 && selectedEmailIds.size === currentEmails.length
                        ? '取消全选'
                        : '全选';
                }
                if (markReadBtn && !isPop3Account) {
                    const isMarking = markReadBtn.dataset.loading === 'true';
                    markReadBtn.disabled = unreadSelectedCount === 0 || isMarking;
                    markReadBtn.title = unreadSelectedCount === 0 ? '所选邮件已全部为已读' : '';
                    if (!isMarking) {
                        markReadBtn.textContent = unreadSelectedCount > 0
                            ? `设为已读${unreadSelectedCount !== selectedEmails.length ? ` (${unreadSelectedCount})` : ''}`
                            : '设为已读';
                    }
                }
            } else {
                bar.style.display = 'none';
                panel?.classList.remove('batch-toolbar-active');
                if (markReadBtn) {
                    markReadBtn.disabled = isPop3Account;
                    markReadBtn.dataset.loading = 'false';
                    markReadBtn.textContent = '设为已读';
                    markReadBtn.title = isPop3Account ? 'POP3 不支持标记已读' : '';
                }
            }
        }

        function toggleSelectAllEmails() {
            if (!currentEmails.length) return;

            const shouldClear = selectedEmailIds.size === currentEmails.length;
            if (shouldClear) {
                selectedEmailIds.clear();
            } else {
                currentEmails.forEach(email => selectedEmailIds.add(email.id));
            }
            renderEmailList(currentEmails);
        }

        function clearEmailSelection() {
            if (selectedEmailIds.size === 0) return;
            selectedEmailIds.clear();
            renderEmailList(currentEmails);
        }

        async function markSelectedEmailsAsRead() {
            const btn = document.getElementById('batchMarkReadBtn');
            if (!btn || btn.disabled) return;

            const unreadItems = getSelectedEmailItems()
                .filter(email => email.is_read === false)
                .map(email => ({
                    id: email.id,
                    folder: email.folder || currentFolder || 'inbox',
                    id_mode: email.id_mode || ''
                }));

            if (!unreadItems.length) {
                showToast('所选邮件已全部为已读');
                return;
            }

            btn.disabled = true;
            btn.dataset.loading = 'true';
            btn.textContent = '设置中...';

            try {
                await requestMarkEmailsAsRead(unreadItems);
            } finally {
                btn.dataset.loading = 'false';
                updateEmailBatchActionBar();
            }
        }

        function buildEmailDeleteItems(sourceItems) {
            return (sourceItems || [])
                .map(item => {
                    if (!item) {
                        return null;
                    }
                    if (typeof item !== 'object') {
                        const messageId = String(item || '').trim();
                        if (!messageId) {
                            return null;
                        }
                        return {
                            id: messageId,
                            folder: currentFolder || 'inbox',
                            id_mode: ''
                        };
                    }
                    const messageId = String(item.id || item.message_id || '').trim();
                    if (!messageId) {
                        return null;
                    }
                    return {
                        id: messageId,
                        folder: String(item.folder || currentFolder || 'inbox'),
                        id_mode: String(item.id_mode || item.idMode || '').trim()
                    };
                })
                .filter(Boolean);
        }

        async function confirmBatchDeleteEmails() {
            if (selectedEmailIds.size === 0) return;

            if (!(await showConfirmModal(`确定要永久删除选中的 ${selectedEmailIds.size} 封邮件吗？此操作不可恢复！`, { title: '批量删除邮件', confirmText: '确认删除' }))) {
                return;
            }

            await deleteEmails(getSelectedEmailItems());
        }

        async function confirmDeleteCurrentEmail() {
            if (isTempEmailGroup) return;
            if (!currentEmailDetail || !currentEmailDetail.id) return;

            if (!(await showConfirmModal('确定要永久删除这封邮件吗？此操作不可恢复！', { title: '删除邮件', confirmText: '确认删除' }))) {
                return;
            }

            await deleteEmails([currentEmailDetail]);
        }

        function removeDeletedEmailsFromCachedLists(deletedIds, account = currentAccount) {
            const normalizedIds = new Set(Array.from(deletedIds || []).map(id => String(id)));
            if (!normalizedIds.size) {
                return;
            }

            const cachePrefix = `${account || ''}_`;
            Object.entries(emailListCache).forEach(([cacheKey, cacheValue]) => {
                if (!cacheKey.startsWith(cachePrefix) || !Array.isArray(cacheValue?.emails)) {
                    return;
                }
                cacheValue.emails = cacheValue.emails.filter(email => !normalizedIds.has(String(email.id)));
                cacheValue.skip = cacheValue.emails.length;
                if (typeof cacheValue.local_retention_count === 'number') {
                    cacheValue.local_retention_count = Math.max(0, cacheValue.local_retention_count - normalizedIds.size);
                }
            });
            evictEmailDetailCacheIds(deletedIds, account);
        }

        async function deleteEmails(sourceItems) {
            const items = buildEmailDeleteItems(sourceItems);
            if (!items.length) {
                return;
            }

            showToast('正在删除...', 'info');

            try {
                const response = await fetch('/api/emails/delete', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        email: currentAccount,
                        method: getRemoteMailboxMethodFallback(),
                        folder: currentFolder,
                        items
                    })
                });

                const result = await response.json();
                const deletedIdList = Array.isArray(result.deleted_ids) && result.deleted_ids.length
                    ? result.deleted_ids
                    : (Array.isArray(result.updated_ids) ? result.updated_ids : []);
                const deletedIds = new Set(
                    (deletedIdList.length ? deletedIdList : (result.success ? items.map(item => item.id) : []))
                        .map(id => String(id))
                );

                if (result.success || deletedIds.size > 0) {
                    if (result.success && result.failed_count === 0) {
                        showToast(`成功删除 ${result.success_count || deletedIds.size} 封邮件`);
                    } else if (deletedIds.size > 0) {
                        showToast(`已删除 ${deletedIds.size} 封，失败 ${result.failed_count || 0} 封`, 'warning');
                    }

                    currentEmails = currentEmails.filter(e => !deletedIds.has(String(e.id)));
                    removeDeletedEmailsFromCachedLists(deletedIds);
                    selectedEmailIds.clear();
                    if (currentEmailId && deletedIds.has(String(currentEmailId))) {
                        currentEmailId = null;
                    }

                    renderEmailList(currentEmails);

                    // If current viewed email was deleted, clear view
                    if (currentEmailDetail && deletedIds.has(String(currentEmailDetail.id))) {
                        currentEmailId = null;
                        currentEmailDetail = null;
                        clearEmailOtpBannerSlot();
                        document.getElementById('emailDetail').innerHTML = `
                            <div class="empty-state">
                                <div class="empty-state-icon">🗑️</div>
                                <div class="empty-state-text">邮件已删除</div>
                            </div>
                        `;
                        document.getElementById('emailDetailToolbar').style.display = 'none';
                    }

                    // If errors
                    if (result.failed_count > 0) {
                        console.warn('Deletion errors:', result.errors);
                    }
                } else {
                    const errorMessage = result.error && result.error.message
                        ? result.error.message
                        : (result.error || '未知错误');
                    showToast('删除失败: ' + errorMessage, 'error');
                }
            } catch (e) {
                showToast('网络错误', 'error');
                console.error(e);
            }
        }

        // ==================== 邮件详情内存缓存与静默预加载 ====================
        const EMAIL_DETAIL_CACHE_MAX_SIZE = 80;
        const emailDetailCache = new Map();
        const emailDetailPrefetchInflight = new Map();
        let topEmailsPrefetchTimer = null;
        let hoverPrefetchTimer = null;
        let lastHoverPrefetchKey = '';

        function getEmailDetailCacheKey(account, folder, messageId, idMode = '') {
            return `${String(account || '').trim().toLowerCase()}|${String(folder || 'inbox').trim().toLowerCase()}|${String(messageId || '')}|${String(idMode || '').trim().toLowerCase()}`;
        }

        function getCachedEmailDetail(cacheKey) {
            if (!cacheKey || !emailDetailCache.has(cacheKey)) {
                return null;
            }
            const value = emailDetailCache.get(cacheKey);
            // LRU 刷新位置
            emailDetailCache.delete(cacheKey);
            emailDetailCache.set(cacheKey, value);
            return value;
        }

        function setCachedEmailDetail(cacheKey, detail) {
            if (!cacheKey || !detail) return;
            if (emailDetailCache.has(cacheKey)) {
                emailDetailCache.delete(cacheKey);
            } else if (emailDetailCache.size >= EMAIL_DETAIL_CACHE_MAX_SIZE) {
                const oldestKey = emailDetailCache.keys().next().value;
                if (oldestKey !== undefined) {
                    emailDetailCache.delete(oldestKey);
                }
            }
            emailDetailCache.set(cacheKey, detail);
        }

        function clearEmailDetailCacheForAccount(account = currentAccount) {
            const prefix = `${String(account || '').trim().toLowerCase()}|`;
            if (prefix === '|') return;
            Array.from(emailDetailCache.keys()).forEach((key) => {
                if (key.startsWith(prefix)) {
                    emailDetailCache.delete(key);
                }
            });
        }

        function evictEmailDetailCacheIds(deletedIds, account = currentAccount) {
            const normalizedIds = new Set(Array.from(deletedIds || []).map(id => String(id)));
            if (!normalizedIds.size) return;
            const prefix = `${String(account || '').trim().toLowerCase()}|`;
            Array.from(emailDetailCache.entries()).forEach(([key, detail]) => {
                if (key.startsWith(prefix) && detail && normalizedIds.has(String(detail.id))) {
                    emailDetailCache.delete(key);
                }
            });
        }

        function fetchEmailDetailPayload(account, messageId, requestFolder, selectedEmail = {}) {
            const cacheKey = getEmailDetailCacheKey(account, requestFolder, messageId, selectedEmail?.id_mode || '');
            const existingPromise = emailDetailPrefetchInflight.get(cacheKey);
            if (existingPromise) {
                return existingPromise;
            }

            const requestUrl = buildEmailDetailRequestUrl(messageId, requestFolder, selectedEmail);
            const promise = fetchWithTimeout(
                requestUrl,
                {
                    timeoutMs: EMAIL_DETAIL_REQUEST_TIMEOUT_MS,
                    timeoutMessage: '加载邮件详情超时，请稍后重试'
                }
            ).then(response => response.json()).then(data => {
                if (data && data.success && data.email) {
                    const normalizedDetail = {
                        ...data.email,
                        folder: requestFolder,
                        id_mode: data.email?.id_mode || selectedEmail?.id_mode || ''
                    };
                    setCachedEmailDetail(cacheKey, normalizedDetail);
                }
                return data;
            }).finally(() => {
                if (emailDetailPrefetchInflight.get(cacheKey) === promise) {
                    emailDetailPrefetchInflight.delete(cacheKey);
                }
            });

            emailDetailPrefetchInflight.set(cacheKey, promise);
            return promise;
        }

        function prefetchEmailDetail(selectedEmail) {
            if (!selectedEmail || !selectedEmail.id || isTempEmailGroup || !currentAccount || currentMethod === 'cloudflare-admin') {
                return Promise.resolve();
            }
            const accountSnapshot = currentAccount;
            const requestFolder = currentFolder === 'all'
                ? (selectedEmail.folder || 'inbox')
                : currentFolder;
            const cacheKey = getEmailDetailCacheKey(accountSnapshot, requestFolder, selectedEmail.id, selectedEmail.id_mode || '');
            if (emailDetailCache.has(cacheKey) || emailDetailPrefetchInflight.has(cacheKey)) {
                return Promise.resolve();
            }
            return fetchEmailDetailPayload(accountSnapshot, selectedEmail.id, requestFolder, selectedEmail)
                .catch(() => null);
        }

        function scheduleTopEmailsDetailPrefetch(emails) {
            if (topEmailsPrefetchTimer) {
                clearTimeout(topEmailsPrefetchTimer);
                topEmailsPrefetchTimer = null;
            }
            if (isTempEmailGroup || !currentAccount || currentMethod === 'cloudflare-admin') {
                return;
            }
            const candidates = Array.isArray(emails) ? emails.slice(0, 2) : [];
            if (!candidates.length) {
                return;
            }
            const accountSnapshot = currentAccount;
            const folderSnapshot = currentFolder;
            topEmailsPrefetchTimer = setTimeout(async () => {
                topEmailsPrefetchTimer = null;
                for (const item of candidates) {
                    if (currentAccount !== accountSnapshot || currentFolder !== folderSnapshot || isTempEmailGroup) {
                        return;
                    }
                    await prefetchEmailDetail(item);
                }
            }, 140);
        }

        function handleEmailListPointerOver(event) {
            if (isTempEmailGroup || !currentAccount || currentMethod === 'cloudflare-admin') {
                return;
            }
            const emailItem = event.target && typeof event.target.closest === 'function'
                ? event.target.closest('.email-item[data-email-id]')
                : null;
            if (!emailItem) return;
            const emailId = emailItem.dataset.emailId || '';
            if (!emailId) return;
            const hoverKey = `${currentAccount}|${currentFolder}|${emailId}`;
            if (hoverKey === lastHoverPrefetchKey) return;
            lastHoverPrefetchKey = hoverKey;

            if (hoverPrefetchTimer) {
                clearTimeout(hoverPrefetchTimer);
            }
            hoverPrefetchTimer = setTimeout(() => {
                hoverPrefetchTimer = null;
                const targetEmail = currentEmails.find(item => String(item.id) === String(emailId));
                if (targetEmail) {
                    void prefetchEmailDetail(targetEmail);
                }
            }, 90);
        }

        // 选择邮件
        async function selectEmail(messageId, index) {
            currentEmailId = messageId;
            const selectedEmail = currentEmails.find(email => email.id === messageId);
            const requestFolder = currentFolder === 'all'
                ? (selectedEmail?.folder || 'inbox')
                : currentFolder;
            const cacheKey = getEmailDetailCacheKey(currentAccount, requestFolder, messageId, selectedEmail?.id_mode || '');
            const modalTitle = document.getElementById('emailDetailModalTitle');
            if (modalTitle) {
                modalTitle.textContent = selectedEmail?.subject || '邮件详情';
            }
            // 更新 UI
            document.querySelectorAll('.email-item').forEach((item, i) => {
                item.classList.toggle('active', i === index);
            });
            document.querySelectorAll('#emailFilmstripGrid .thread-lens').forEach(btn => {
                btn.classList.toggle('is-active', btn.dataset.filmstripEmailId === String(messageId));
            });

            // 重置信任模式
            const trustCheckbox = document.getElementById('trustEmailCheckbox');
            trustCheckbox.checked = false;
            isTrustedMode = false;
            updateTrustToggleState(trustCheckbox);

            // 显示工具栏
            document.getElementById('emailDetailToolbar').style.display = 'flex';
            const deleteBtn = document.querySelector('#emailDetailToolbar .batch-btn.danger');
            if (deleteBtn) deleteBtn.style.display = '';
            showMobileEmailDetail();

            const detailRequestSeq = (window._emailDetailRequestSeq = (window._emailDetailRequestSeq || 0) + 1);
            const cachedDetail = getCachedEmailDetail(cacheKey);
            if (cachedDetail) {
                currentEmailDetail = {
                    ...cachedDetail,
                    folder: requestFolder,
                    id_mode: cachedDetail.id_mode || selectedEmail?.id_mode || ''
                };
                renderEmailDetail(currentEmailDetail);
                if (selectedEmail?.is_read === false) {
                    void requestMarkEmailsAsRead([{
                        id: messageId,
                        folder: requestFolder,
                        id_mode: selectedEmail.id_mode || ''
                    }], { silent: true });
                }
                return;
            }

            // 加载邮件详情（若已有悬停/首封预加载请求在途，直接复用）
            clearEmailOtpBannerSlot();
            const container = document.getElementById('emailDetail');
            container.innerHTML = '<div class="loading"><div class="loading-spinner"></div></div>';

            try {
                const data = await fetchEmailDetailPayload(currentAccount, messageId, requestFolder, selectedEmail);
                if (detailRequestSeq !== window._emailDetailRequestSeq) {
                    return;
                }

                if (data.success) {
                    currentEmailDetail = {
                        ...data.email,
                        folder: requestFolder,
                        id_mode: data.email?.id_mode || selectedEmail?.id_mode || ''
                    };
                    setCachedEmailDetail(cacheKey, currentEmailDetail);
                    renderEmailDetail(currentEmailDetail);
                    if (selectedEmail?.is_read === false) {
                        void requestMarkEmailsAsRead([{
                            id: messageId,
                            folder: requestFolder,
                            id_mode: selectedEmail.id_mode || ''
                        }], { silent: true });
                    }
                } else {
                    handleApiError(data, '加载邮件详情失败');
                    const detailErrorMessage = data.error?.message
                        || (typeof data.error === 'string' ? data.error : '')
                        || '加载失败';
                    const hasProtocolDetails = data.details
                        && typeof data.details === 'object'
                        && Object.keys(data.details).length > 0;
                    if (hasProtocolDetails) {
                        window._lastFetchErrorDetails = data.details;
                    }
                    container.innerHTML = `
                        <div class="empty-state">
                            ${renderEmptyStateVectorIcon('⚠️')}
                            <div class="empty-state-text"></div>
                            ${hasProtocolDetails ? '<div class="empty-state-actions" style="margin-top:12px;"><button type="button" class="empty-state-refresh-btn email-detail-error-link">查看技术详情</button></div>' : ''}
                        </div>
                    `;
                    const errorText = container.querySelector('.empty-state-text');
                    if (errorText) {
                        errorText.textContent = detailErrorMessage;
                    }
                    const detailLink = container.querySelector('.email-detail-error-link');
                    if (detailLink) {
                        detailLink.addEventListener('click', () => {
                            showEmailFetchErrorModal(window._lastFetchErrorDetails);
                        });
                    }
                }
            } catch (error) {
                if (detailRequestSeq !== window._emailDetailRequestSeq) {
                    return;
                }
                const errorMessage = isTimeoutAbortError(error)
                    ? '加载邮件详情超时，请重试'
                    : '网络错误，请重试';
                container.innerHTML = renderEmptyStateMarkup('⚠️', errorMessage);
            }
        }

        // 渲染邮件详情
        function renderEmailDetail(email) {
            cleanupNormalDetailIframeResizeResources();
            const container = document.getElementById('emailDetail');
            const compactMobileMeta = typeof isMobileLayout === 'function' && isMobileLayout();
            const modalTitle = document.getElementById('emailDetailModalTitle');
            if (modalTitle) {
                modalTitle.textContent = email.subject || '邮件详情';
            }

            const isHtml = email.body_type === 'html' ||
                (email.body && (email.body.includes('<html') || email.body.includes('<div') || email.body.includes('<p>')));

            const bodyContent = isHtml
                ? `<iframe id="emailBodyFrame" sandbox="allow-popups allow-popups-to-escape-sandbox" onload="adjustIframeHeight(this)"></iframe>`
                : `<div class="email-body-text">${escapeHtml(email.body)}</div>`;

            const detailMetaRows = `
                <div class="email-detail-meta-row">
                    <span class="email-detail-meta-label">发件人</span>
                    <span class="email-detail-meta-value">${escapeHtml(email.from)}</span>
                </div>
                <div class="email-detail-meta-row">
                    <span class="email-detail-meta-label">收件人</span>
                    <span class="email-detail-meta-value">${escapeHtml(email.to || '-')}</span>
                </div>
                ${email.cc ? `
                <div class="email-detail-meta-row">
                    <span class="email-detail-meta-label">抄送</span>
                    <span class="email-detail-meta-value">${escapeHtml(email.cc)}</span>
                </div>
                ` : ''}
                <div class="email-detail-meta-row">
                    <span class="email-detail-meta-label">时间</span>
                    <span class="email-detail-meta-value">${escapeHtml(formatDate(email.date))}</span>
                </div>
            `;

            const detailOtpCode = typeof extractVerificationCode === 'function'
                ? extractVerificationCode(email.subject, email.body || email.body_preview || '')
                : '';
            if (detailOtpCode && currentAccount && !String(currentAccount).startsWith('__') && typeof setAccountLatestOtp === 'function') {
                setAccountLatestOtp(currentAccount, detailOtpCode);
            }
            const senderShort = extractSenderShortName(email.from);
            const otpBannerHtml = detailOtpCode
                ? `
                <div class="email-detail-otp-banner">
                    <div class="email-detail-otp-banner__info">
                        <span class="email-detail-otp-banner__label">● 已识别一次性登录验证码${senderShort ? ` · 来自 ${escapeHtml(senderShort)}` : ''}</span>
                        <span class="email-detail-otp-banner__code">${escapeHtml(detailOtpCode)}</span>
                    </div>
                    <button type="button" class="email-detail-otp-banner__btn" onclick="copyVerificationCode('${escapeJs(detailOtpCode)}', event)">一键复制验证码</button>
                </div>
                `
                : '';

            const detailHeader = compactMobileMeta
                ? `
                <div class="email-detail-header email-detail-header--compact">
                    <div class="email-detail-subject">${escapeHtml(email.subject || '无主题')}</div>
                    <div class="email-detail-meta-inline">
                        <span class="email-detail-meta-inline__from">${escapeHtml(email.from || '未知发件人')}</span>
                        <span class="email-detail-meta-inline__dot"></span>
                        <span class="email-detail-meta-inline__time">${escapeHtml(formatDate(email.date))}</span>
                    </div>
                    <details class="email-detail-meta-collapsible">
                        <summary class="email-detail-meta-collapsible__summary">查看邮件信息</summary>
                        <div class="email-detail-meta email-detail-meta--compact">
                            ${detailMetaRows}
                        </div>
                    </details>
                </div>
                `
                : `
                <div class="email-detail-header">
                    <div class="email-detail-subject">${escapeHtml(email.subject || '无主题')}</div>
                    <div class="email-detail-meta-strip">
                        <span>发件人：<strong>${escapeHtml(email.from || '-')}</strong></span>
                        <span class="email-detail-meta-strip__sep">·</span>
                        <span>收件账号：<strong>${escapeHtml(email.to || currentAccount || '-')}</strong></span>
                        <span class="email-detail-meta-strip__sep">·</span>
                        <span>${escapeHtml(formatDate(email.date))}</span>
                    </div>
                    ${email.cc ? `<div class="email-detail-meta">${detailMetaRows}</div>` : ''}
                </div>
                `;

            const otpSlot = document.getElementById('emailOtpBannerSlot');
            if (otpSlot) {
                if (otpBannerHtml) {
                    otpSlot.innerHTML = otpBannerHtml;
                    otpSlot.hidden = false;
                } else {
                    otpSlot.innerHTML = '';
                    otpSlot.hidden = true;
                }
            }

            container.innerHTML = `
                <div class="email-detail-container">
                    ${!otpSlot ? otpBannerHtml : ''}
                    <div class="email-detail-paper">
                        ${detailHeader}
                        <div class="email-detail-body">
                            ${renderAttachmentSection(email)}
                            ${bodyContent}
                        </div>
                    </div>
                </div>
            `;
            const detailSheet = container?.closest('.email-detail-sheet');
            if (detailSheet) {
                detailSheet.scrollTop = 0;
            }

            // 如果是 HTML 内容，设置沙箱隔离 iframe 内容（始终经 DOMPurify 净化，绝不绕过过滤）
            if (isHtml) {
                const iframe = document.getElementById('emailBodyFrame');
                if (iframe) {
                    iframe.srcdoc = buildSanitizedEmailSrcdoc(email.body || '', Boolean(isTrustedMode));
                }
            }
        }

        function sanitizeEmailInlineCss(rawStyle) {
            const cleaned = String(rawStyle || '').replace(/\/\*[\s\S]*?\*\//g, '');
            if (!cleaned.trim()) {
                return '';
            }
            const safeDeclarations = [];
            cleaned.split(';').forEach(decl => {
                const trimmed = decl.trim();
                if (!trimmed) {
                    return;
                }
                const colonIdx = trimmed.indexOf(':');
                if (colonIdx <= 0) {
                    return;
                }
                const prop = trimmed.slice(0, colonIdx).trim().toLowerCase();
                const val = trimmed.slice(colonIdx + 1).trim();
                if (!prop || !val || !/^[a-z-]+$/.test(prop)) {
                    return;
                }
                if (/(?:url|expression|image-set)\s*\(|@import|-moz-binding|behavior\s*:|javascript\s*:|vbscript\s*:|data\s*:/i.test(val)) {
                    return;
                }
                if (prop === 'position' && /^(?:fixed|sticky)\b/i.test(val)) {
                    return;
                }
                if (prop === 'behavior' || prop === '-moz-binding') {
                    return;
                }
                safeDeclarations.push(`${prop}: ${val}`);
            });
            return safeDeclarations.join('; ');
        }

        function buildSanitizedEmailSrcdoc(rawHtml, allowExternalImages = false) {
            const sourceHtml = String(rawHtml || '');
            let sanitizedBody = '';
            let blockedRemoteImages = 0;

            if (window.DOMPurify && typeof window.DOMPurify.sanitize === 'function') {
                const safeDataImageRe = /^data:image\/(?:png|jpe?g|gif|webp);base64,[a-z0-9+/=\s]+$/i;
                const safeExternalUrlRe = /^https?:\/\//i;
                const safeLinkRe = /^(?:https?:\/\/|mailto:)/i;
                const hook = (node) => {
                    if (!node || typeof node.hasAttribute !== 'function') {
                        return;
                    }
                    if (node.hasAttribute('style')) {
                        const safeCss = sanitizeEmailInlineCss(node.getAttribute('style'));
                        if (safeCss) {
                            node.setAttribute('style', safeCss);
                        } else {
                            node.removeAttribute('style');
                        }
                    }
                    const tagName = String(node.tagName || '').toUpperCase();
                    if (tagName === 'A') {
                        const href = String(node.getAttribute('href') || '').trim();
                        if (href && safeLinkRe.test(href)) {
                            node.setAttribute('target', '_blank');
                            node.setAttribute('rel', 'noopener noreferrer');
                        } else {
                            node.removeAttribute('href');
                            node.removeAttribute('target');
                            node.removeAttribute('rel');
                        }
                    } else if (tagName === 'IMG') {
                        const src = String(node.getAttribute('src') || '').trim();
                        if (!src) {
                            node.removeAttribute('src');
                            return;
                        }
                        if (safeDataImageRe.test(src)) {
                            node.setAttribute('referrerpolicy', 'no-referrer');
                            node.setAttribute('loading', 'lazy');
                            return;
                        }
                        if (safeExternalUrlRe.test(src)) {
                            if (allowExternalImages) {
                                node.setAttribute('referrerpolicy', 'no-referrer');
                                node.setAttribute('loading', 'lazy');
                            } else {
                                blockedRemoteImages += 1;
                                node.removeAttribute('src');
                                const altText = String(node.getAttribute('alt') || '').trim();
                                node.setAttribute('alt', altText || '[已拦截远程图片]');
                            }
                            return;
                        }
                        node.removeAttribute('src');
                    }
                };

                try {
                    window.DOMPurify.addHook('afterSanitizeAttributes', hook);
                    sanitizedBody = window.DOMPurify.sanitize(sourceHtml, {
                        USE_PROFILES: { html: true },
                        ALLOWED_TAGS: [
                            'a', 'b', 'i', 'u', 'strong', 'em', 'p', 'br', 'div', 'span', 'img',
                            'table', 'tr', 'td', 'th', 'thead', 'tbody', 'tfoot', 'ul', 'ol', 'li',
                            'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'blockquote', 'pre', 'code', 'hr',
                            'center', 'small', 'sub', 'sup', 's', 'del', 'ins', 'font'
                        ],
                        ALLOWED_ATTR: [
                            'href', 'src', 'alt', 'title', 'style', 'class', 'width', 'height',
                            'align', 'valign', 'bgcolor', 'color', 'border', 'cellpadding',
                            'cellspacing', 'colspan', 'rowspan', 'target', 'rel', 'referrerpolicy', 'loading'
                        ],
                        ALLOW_DATA_ATTR: false,
                        FORBID_TAGS: [
                            'script', 'style', 'iframe', 'object', 'embed', 'form', 'input', 'button',
                            'textarea', 'select', 'meta', 'base', 'link', 'svg', 'math', 'audio', 'video', 'source'
                        ],
                        FORBID_ATTR: ['onerror', 'onload', 'onclick', 'onmouseover', 'onfocus', 'onblur', 'srcset', 'formaction']
                    });
                } finally {
                    window.DOMPurify.removeHook('afterSanitizeAttributes');
                }
            } else {
                // 离线或库不可用时降级为纯文本转义，防止未净化 HTML 直接注入
                sanitizedBody = `<pre style="white-space:pre-wrap;word-break:break-word;">${escapeHtml(sourceHtml)}</pre>`;
            }

            const blockedNoticeHtml = blockedRemoteImages > 0
                ? `<div class="mail-remote-img-notice">已默认拦截 ${blockedRemoteImages} 张远程图片以保护隐私与防追踪，如需查看请勾选右上角「加载外链」。</div>`
                : '';

            return `<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <meta name="referrer" content="no-referrer">
    <style>
        html {
            height: 100%;
        }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, 'PingFang SC', 'Microsoft YaHei', sans-serif;
            font-size: 15px;
            line-height: 1.65;
            color: #1e293b;
            margin: 0;
            padding: 18px 22px 28px;
            background-color: #ffffff;
            min-height: 100%;
            box-sizing: border-box;
            overflow-x: auto;
            overflow-y: auto;
            word-break: break-word;
        }
        img {
            max-width: 100%;
            height: auto;
        }
        img:not([src]) {
            display: inline-block;
            padding: 2px 6px;
            border-radius: 6px;
            border: 1px dashed #cbd5e1;
            background: #f8fafc;
            color: #64748b;
            font-size: 12px;
        }
        table {
            max-width: 100%;
        }
        a {
            color: #0284c7;
        }
        .mail-remote-img-notice {
            margin: 0 0 14px;
            padding: 8px 12px;
            border-radius: 10px;
            background: #f0f9ff;
            border: 1px solid #bae6fd;
            color: #0369a1;
            font-size: 12.5px;
            line-height: 1.5;
        }
    </style>
</head>
<body>${blockedNoticeHtml}${sanitizedBody}</body>
</html>`;
        }

        function measureIframeContentHeight(iframe) {
            if (!iframe || !iframe.contentDocument) {
                return 0;
            }
            const doc = iframe.contentDocument;
            const body = doc.body;
            const html = doc.documentElement;
            if (!body || !html) {
                return 0;
            }
            const bodyHeight = Math.max(body.scrollHeight || 0, body.offsetHeight || 0);
            let maxChildBottom = 0;
            const children = body.children;
            for (let i = 0; i < children.length; i += 1) {
                const rect = children[i].getBoundingClientRect();
                if (rect && Number.isFinite(rect.bottom)) {
                    maxChildBottom = Math.max(maxChildBottom, rect.bottom);
                }
            }
            const bodyStyle = doc.defaultView ? doc.defaultView.getComputedStyle(body) : null;
            const paddingBottom = bodyStyle ? (parseFloat(bodyStyle.paddingBottom) || 0) : 0;
            const marginBottom = bodyStyle ? (parseFloat(bodyStyle.marginBottom) || 0) : 0;
            const measuredFromChildren = maxChildBottom > 0
                ? Math.ceil(maxChildBottom + paddingBottom + marginBottom)
                : 0;
            const currentFrameHeight = iframe.clientHeight || 0;
            const htmlScrollHeight = html.scrollHeight || 0;
            const overflowedHtmlHeight = htmlScrollHeight > currentFrameHeight + 2 ? htmlScrollHeight : 0;
            return Math.max(bodyHeight, measuredFromChildren, overflowedHtmlHeight);
        }

        // 动态调整 iframe 高度
        function adjustIframeHeight(iframe) {
            cleanupNormalDetailIframeResizeResources();
            try {
                const adjustHeight = () => {
                    if (!iframe.isConnected) {
                        return;
                    }
                    const contentHeight = measureIframeContentHeight(iframe);
                    if (contentHeight > 0) {
                        const nextHeight = Math.max(contentHeight + 28, 360);
                        const currentHeight = parseFloat(iframe.style.height) || 0;
                        if (Math.abs(currentHeight - nextHeight) > 2) {
                            iframe.style.height = nextHeight + 'px';
                        }
                    }
                };

                adjustHeight();
                [100, 300, 500, 1000, 2000].forEach(delay => {
                    normalDetailIframeResizeResources.timers.push(window.setTimeout(adjustHeight, delay));
                });

                if (iframe.contentDocument && iframe.contentDocument.body) {
                    normalDetailIframeResizeResources.observer = new MutationObserver(adjustHeight);
                    normalDetailIframeResizeResources.observer.observe(iframe.contentDocument.body, {
                        childList: true,
                        subtree: true,
                        attributes: true
                    });

                    if (typeof ResizeObserver === 'function') {
                        normalDetailIframeResizeResources.resizeObserver = new ResizeObserver(adjustHeight);
                        normalDetailIframeResizeResources.resizeObserver.observe(iframe.contentDocument.body);
                    }

                    const images = iframe.contentDocument.querySelectorAll('img');
                    images.forEach(img => {
                        img.addEventListener('load', adjustHeight);
                        img.addEventListener('error', adjustHeight);
                    });
                }
            } catch (e) {
                console.log('Cannot adjust iframe height:', e);
            }
        }

        // 全屏查看邮件
        let currentFullscreenEmail = null;
        let currentRawEmailSource = '';
        let currentRawEmailFilename = 'message.eml';

        function openFullscreenEmail() {
            const emailDetail = document.getElementById('emailDetail');
            const modal = document.getElementById('fullscreenEmailModal');
            const content = document.getElementById('fullscreenEmailContent');
            const title = document.getElementById('fullscreenEmailTitle');

            // 获取当前邮件的标题
            const subjectElement = emailDetail.querySelector('.email-detail-subject');
            if (subjectElement) {
                title.textContent = subjectElement.textContent;
            }

            // 克隆邮件内容
            const emailHeader = emailDetail.querySelector('.email-detail-header');
            const emailBody = emailDetail.querySelector('.email-detail-body');

            if (emailHeader && emailBody) {
                cleanupFullscreenIframeResizeResources();
                // 清空内容
                content.innerHTML = '';

                // 克隆头部信息
                const headerClone = emailHeader.cloneNode(true);
                content.appendChild(headerClone);

                // 处理邮件正文
                const iframe = emailBody.querySelector('iframe');
                const textContent = emailBody.querySelector('.email-body-text');

                if (iframe) {
                    // 如果是 HTML 邮件，创建新的零同源权限沙箱隔离 iframe
                    const newIframe = document.createElement('iframe');
                    newIframe.id = 'fullscreenEmailBodyFrame';
                    newIframe.setAttribute('sandbox', 'allow-popups allow-popups-to-escape-sandbox');
                    newIframe.style.width = '100%';
                    newIframe.style.border = 'none';
                    newIframe.style.backgroundColor = '#ffffff';

                    if (currentEmailDetail && typeof currentEmailDetail.body === 'string') {
                        newIframe.srcdoc = buildSanitizedEmailSrcdoc(currentEmailDetail.body, Boolean(isTrustedMode));
                    } else if (iframe.srcdoc) {
                        newIframe.srcdoc = iframe.srcdoc;
                    }

                    content.appendChild(newIframe);

                    newIframe.onload = function () {
                        adjustFullscreenIframeHeight(newIframe);
                    };
                } else if (textContent) {
                    // 如果是纯文本邮件，直接克隆
                    const textClone = textContent.cloneNode(true);
                    content.appendChild(textClone);
                }

                // 显示模态框
                modal.classList.add('show');
                updateModalBodyState();
            }
        }

        // 切换信任模式
        function updateTrustToggleState(checkbox) {
            checkbox?.closest('.email-trust-toggle')?.classList.toggle('is-active', !!checkbox?.checked);
        }

        async function toggleTrustMode(checkbox) {
            updateTrustToggleState(checkbox);
            if (checkbox.checked) {
                if (await showConfirmModal('启用「加载外链」将允许加载邮件中的远程图片（脚本与危险标签仍会被严格拦截）。\n\n注意：加载远程图片可能会向发件方图片服务器暴露您的访问时间或网络地址。确定继续吗？', { title: '加载邮件外链图片', confirmText: '确认加载', danger: false })) {
                    isTrustedMode = true;
                    if (currentEmailDetail) {
                        renderEmailDetail(currentEmailDetail);
                    }
                } else {
                    checkbox.checked = false;
                    updateTrustToggleState(checkbox);
                }
            } else {
                isTrustedMode = false;
                if (currentEmailDetail) {
                    renderEmailDetail(currentEmailDetail);
                }
            }
        }

        function closeFullscreenEmail() {
            cleanupFullscreenIframeResizeResources();
            const modal = document.getElementById('fullscreenEmailModal');
            if (!modal) return;
            modal.classList.remove('show');
            updateModalBodyState();
        }

        async function openRawEmailModal() {
            if (!currentEmailDetail || !currentEmailDetail.id || !currentAccount) {
                showToast('请先选择一封邮件', 'warning');
                return;
            }

            const modal = document.getElementById('rawEmailModal');
            const content = document.getElementById('rawEmailContent');
            const title = document.getElementById('rawEmailTitle');
            const warning = document.getElementById('rawEmailWarning');
            if (!modal || !content) return;

            currentRawEmailSource = '';
            currentRawEmailFilename = `${currentEmailDetail.id || 'message'}.eml`;
            title.textContent = currentEmailDetail.subject ? `原始邮件：${currentEmailDetail.subject}` : '原始邮件';
            warning.textContent = '原始邮件包含完整邮件头和路由信息，请谨慎分享。';
            content.textContent = '正在加载原始邮件源码...';
            modal.classList.add('show');
            updateModalBodyState();

            const folder = encodeURIComponent(currentEmailDetail.folder || currentFolder || 'inbox');
            const method = encodeURIComponent(getCurrentEmailRemoteActionMethod(currentEmailDetail));
            try {
                const response = await fetchWithTimeout(
                    `/api/email/${encodeURIComponent(currentAccount)}/${encodeURIComponent(currentEmailDetail.id)}/raw?method=${method}&folder=${folder}`,
                    {
                        timeoutMs: EMAIL_DETAIL_REQUEST_TIMEOUT_MS,
                        timeoutMessage: '加载原始邮件超时，请稍后重试'
                    }
                );
                const data = await response.json();
                if (!data.success) {
                    handleApiError(data, '加载原始邮件失败');
                    content.textContent = data.error && data.error.message ? data.error.message : (data.error || '加载原始邮件失败');
                    return;
                }
                currentRawEmailSource = data.raw || '';
                currentRawEmailFilename = data.filename || currentRawEmailFilename;
                if (data.warning) {
                    warning.textContent = data.warning;
                }
                content.textContent = currentRawEmailSource || '原始邮件为空';
            } catch (error) {
                const errorMessage = isTimeoutAbortError(error)
                    ? '加载原始邮件超时，请重试'
                    : '网络错误，请重试';
                content.textContent = errorMessage;
                showToast(errorMessage, 'error');
            }
        }

        function closeRawEmailModal() {
            const modal = document.getElementById('rawEmailModal');
            if (!modal) return;
            modal.classList.remove('show');
            updateModalBodyState();
        }

        function closeRawEmailOnBackdrop(event) {
            if (event.target.id === 'rawEmailModal') {
                closeRawEmailModal();
            }
        }

        async function copyRawEmailSource() {
            if (!currentRawEmailSource) {
                showToast('暂无可复制的原始邮件内容', 'warning');
                return;
            }
            try {
                await navigator.clipboard.writeText(currentRawEmailSource);
                showToast('原始邮件已复制');
            } catch (error) {
                showToast('复制失败，请手动选择复制', 'error');
            }
        }

        function downloadRawEmailSource() {
            if (!currentRawEmailSource) {
                showToast('暂无可下载的原始邮件内容', 'warning');
                return;
            }
            const blob = new Blob([currentRawEmailSource], { type: 'message/rfc822;charset=utf-8' });
            triggerAttachmentDownload(blob, currentRawEmailFilename || 'message.eml');
            showToast('原始邮件下载已开始');
        }

        function closeFullscreenEmailOnBackdrop(event) {
            // 只有点击背景时才关闭，点击内容区域不关闭
            if (event.target.id === 'fullscreenEmailModal') {
                closeFullscreenEmail();
            }
        }

        function adjustFullscreenIframeHeight(iframe) {
            cleanupFullscreenIframeResizeResources();
            try {
                const adjustHeight = () => {
                    if (!iframe.isConnected) {
                        return;
                    }
                    const contentHeight = measureIframeContentHeight(iframe);
                    if (contentHeight > 0) {
                        const nextHeight = Math.max(contentHeight + 36, 400);
                        const currentHeight = parseFloat(iframe.style.height) || 0;
                        if (Math.abs(currentHeight - nextHeight) > 2) {
                            iframe.style.height = nextHeight + 'px';
                        }
                    }
                };

                adjustHeight();
                [100, 300, 500, 1000].forEach(delay => {
                    fullscreenIframeResizeResources.timers.push(window.setTimeout(adjustHeight, delay));
                });

                if (iframe.contentDocument && iframe.contentDocument.body) {
                    fullscreenIframeResizeResources.observer = new MutationObserver(adjustHeight);
                    fullscreenIframeResizeResources.observer.observe(iframe.contentDocument.body, {
                        childList: true,
                        subtree: true,
                        attributes: true
                    });

                    if (typeof ResizeObserver === 'function') {
                        fullscreenIframeResizeResources.resizeObserver = new ResizeObserver(adjustHeight);
                        fullscreenIframeResizeResources.resizeObserver.observe(iframe.contentDocument.body);
                    }

                    const images = iframe.contentDocument.querySelectorAll('img');
                    images.forEach(img => {
                        img.addEventListener('load', adjustHeight);
                        img.addEventListener('error', adjustHeight);
                    });
                }
            } catch (e) {
                console.log('Cannot adjust fullscreen iframe height:', e);
            }
        }
        function closeEmailDetailModal() {
            showEmailList({ scheduleLoadCheck: false });
        }

        function closeEmailDetailModalOnBackdrop(event) {
            if (event.target.id === 'emailDetailModal') {
                closeEmailDetailModal();
            }
        }

        // 关闭邮件详情弹窗并回到邮件列表
        function showEmailList({ scheduleLoadCheck = true } = {}) {
            setEmailDetailPanelOpen(false);
            document.getElementById('emailListPanel')?.classList.remove('hidden');
            const toggleText = document.getElementById('toggleListText');
            if (toggleText) {
                toggleText.textContent = '隐藏列表';
            }
            closeMobilePanels();
            closeNavbarActionsMenu();
            updateMobileContext();
            if (scheduleLoadCheck) {
                scheduleEmailListLoadCheck(0);
            }
        }

        function toggleEmailList() {
            showEmailList();
        }

        // 刷新邮件
        function refreshEmails() {
            if (currentAccount) {
                if (isTempEmailGroup) {
                    if (currentMethod === 'cloudflare-admin') {
                        loadCloudflareGlobalMessages();
                    } else {
                        loadTempEmailMessages(currentAccount);
                    }
                } else {
                    // 清除当前缓存并强制刷新
                    invalidateEmailListCache(currentAccount, currentFolder);
                    clearEmailDetailCacheForAccount(currentAccount);
                    loadEmails(currentAccount, true);
                }
            } else {
                showToast('请先选择一个邮箱账号', 'error');
            }
        }

        function copyTextToClipboard(text, successMessage = '内容已复制') {
            const fallbackCopy = () => {
                const textarea = document.createElement('textarea');
                textarea.value = text;
                document.body.appendChild(textarea);
                textarea.select();
                document.execCommand('copy');
                document.body.removeChild(textarea);
                showToast(successMessage, 'success');
            };

            if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
                return navigator.clipboard.writeText(text).then(() => {
                    showToast(successMessage, 'success');
                }).catch(() => {
                    fallbackCopy();
                });
            }

            fallbackCopy();
            return Promise.resolve();
        }

        // 复制邮箱地址
        function copyEmail(email) {
            copyTextToClipboard(email, '邮箱地址已复制');
        }

        // 复制当前邮箱
        function copyCurrentEmail() {
            const emailElement = document.getElementById('currentAccountEmail');
            if (emailElement && emailElement.textContent) {
                const email = emailElement.textContent.replace(' (临时)', '').trim();
                copyEmail(email);
            }
        }

        // 退出登录（POST + CSRF，并清理本地运维缓存）
        async function logout() {
            if (await showConfirmModal('确定要退出登录吗？', { title: '退出登录', confirmText: '确认退出', danger: false })) {
                try {
                    await fetch('/logout', {
                        method: 'POST',
                        headers: { 'Accept': 'application/json' },
                    });
                } catch (e) {
                    // 忽略网络错误，仍继续跳转登录页
                }
                try {
                    const keysToRemove = [
                        'outlook_refresh_runtime_logs',
                        'outlook_refresh_runtime_log_summary',
                        'outlook_account_search_query',
                    ];
                    for (let i = localStorage.length - 1; i >= 0; i -= 1) {
                        const key = localStorage.key(i);
                        if (key && (keysToRemove.includes(key) || key.startsWith('outlook_cloudflare_global_address_filter_'))) {
                            localStorage.removeItem(key);
                        }
                    }
                } catch (e) {
                    // 忽略存储不可用错误
                }
                window.location.href = '/login';
            }
        }
