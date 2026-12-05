        /* global accountsCache, allTags, closeAllModals, closeMobilePanels, closeNavbarActionsMenu, currentGroupId, currentGroupName, deleteCurrentAccount, ensureForwardingSettingsUI, escapeHtml, formatAbsoluteDateTime, getSelectedForwardChannels, groups, handleApiError, hideEditAccountModal, hideModal, hideSettingsModal, invalidateNormalMailRetentionCaches, isTempEmailGroup, isTempImportGroup, loadAccountsByGroup, loadCloudflareChannelsForTempEmails, loadGroups, loadTempEmails, normalizeSmtpForwardProvider, refreshVisibleAccountList, setAppTimeZone, setModalVisible, setSelectedForwardChannels, setShowAccountCreatedAt, setShowAccountSortOrder, setShowGroupId, setNormalMailLocalRetentionEnabled, showConfirmModal, showModal, showToast, syncSmtpProviderUI, toggleRefreshStrategy, updateEditAccountFields, updateImportHint */

        // ==================== 设置相关 ====================
        let settingsScrollSyncBound = false;
        let settingsScrollSyncFrame = 0;
        let lastLoadedWebdavBackupSettings = null;
        let cloudflareSettingsChannels = [];
        let lastNormalMailRetentionStatus = null;
        let lastLoadedSkinSettings = null;
        let normalMailRetentionStatusPollTimer = null;
        let normalMailRetentionStatusPollDelayMs = 0;
        const NORMAL_MAIL_RETENTION_STATUS_INITIAL_POLL_MS = 2000;
        const NORMAL_MAIL_RETENTION_STATUS_MAX_POLL_MS = 10000;
        let editAccountSecretState = {
            accountId: ''
        };

        function parseSettingsBoolean(value) {
            return String(value).toLowerCase() === 'true';
        }

        function formatStorageBytes(bytes) {
            const value = Number(bytes) || 0;
            if (value < 1024) return `${value} B`;
            if (value < 1024 * 1024) return `${(value / 1024).toFixed(1).replace(/\.0$/, '')} KB`;
            if (value < 1024 * 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1).replace(/\.0$/, '')} MB`;
            return `${(value / 1024 / 1024 / 1024).toFixed(1).replace(/\.0$/, '')} GB`;
        }

        function getSecretMask(length) {
            return '*'.repeat(Math.max(6, Number(length) || 0));
        }

        function getSecretEyeIcon(hidden) {
            if (!hidden) {
                return '\
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">\
                        <path d="M3 3l18 18"></path>\
                        <path d="M10.6 10.6a2 2 0 0 0 2.8 2.8"></path>\
                        <path d="M9.5 5.5A10.5 10.5 0 0 1 12 5c6 0 9.5 7 9.5 7a17.6 17.6 0 0 1-2.1 3"></path>\
                        <path d="M6.5 6.5C3.8 8.3 2.5 12 2.5 12s3.5 7 9.5 7a10 10 0 0 0 4.5-1.1"></path>\
                    </svg>';
            }
            return '\
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">\
                    <path d="M2.5 12s3.5-6 9.5-6 9.5 6 9.5 6-3.5 6-9.5 6-9.5-6-9.5-6z"></path>\
                    <circle cx="12" cy="12" r="3"></circle>\
                </svg>';
        }

        const editSecretValuesStore = new WeakMap();

        function resetEditSecretInput(inputId, buttonId, hasSavedValue, secretValue, emptyPlaceholder = '') {
            const input = document.getElementById(inputId);
            const button = document.getElementById(buttonId);
            if (!input) return;

            const mask = hasSavedValue ? getSecretMask((secretValue || '').length) : '';
            input.value = mask;
            input.placeholder = hasSavedValue ? '' : emptyPlaceholder;
            input.dataset.secretHasSaved = hasSavedValue ? 'true' : 'false';
            input.dataset.secretLoaded = hasSavedValue ? 'false' : 'true';
            delete input.dataset.secretValue;
            editSecretValuesStore.set(input, hasSavedValue ? (secretValue || '') : '');
            input.dataset.secretMask = mask;
            input.dataset.secretRevealed = 'false';
            if (button) {
                button.style.display = hasSavedValue ? '' : 'none';
                button.innerHTML = getSecretEyeIcon(true);
            }
        }

        function toggleEditSecretVisibility(inputId, buttonId) {
            const input = document.getElementById(inputId);
            const button = document.getElementById(buttonId);
            if (!input || !button) return;

            const isRevealed = input.dataset.secretRevealed === 'true';
            const isImap = inputId === 'editImapPassword';
            const showLabel = isImap ? '显示 IMAP 密码' : '显示密码';
            const hideLabel = isImap ? '隐藏 IMAP 密码' : '隐藏密码';

            if (isRevealed) {
                input.value = input.dataset.secretMask || '';
                input.dataset.secretRevealed = 'false';
                input.dataset.secretLoaded = 'false';
                button.title = showLabel;
                button.setAttribute('aria-label', showLabel);
                button.innerHTML = getSecretEyeIcon(true);
            } else {
                input.value = editSecretValuesStore.get(input) || '';
                input.dataset.secretRevealed = 'true';
                input.dataset.secretLoaded = 'true';
                button.title = hideLabel;
                button.setAttribute('aria-label', hideLabel);
                button.innerHTML = getSecretEyeIcon(false);
            }
        }

        function clearEditAccountSecrets() {
            resetEditSecretInput('editPassword', 'revealEditPasswordBtn', false, '', '可选');
            resetEditSecretInput('editImapPassword', 'revealEditImapPasswordBtn', false, '', '');
            editAccountSecretState = {
                accountId: ''
            };
        }

        function shouldSubmitSecretInput(input) {
            if (!input) return false;
            if (input.dataset.secretLoaded === 'true') return true;
            if (!input.value) return false;
            if (input.dataset.secretMask && input.value === input.dataset.secretMask) return false;
            return true;
        }

        function updateNormalMailRetentionStats(status = {}) {
            lastNormalMailRetentionStatus = status || {};
            const savedCount = Number(status.saved_message_count || 0);
            const cachedBodyCount = Number(status.cached_body_count || 0);
            const clearStatus = status.clear_status || {};

            const savedEl = document.getElementById('normalMailRetentionSavedCount');
            const cachedEl = document.getElementById('normalMailRetentionCachedBodyCount');
            const estimatedEl = document.getElementById('normalMailRetentionEstimatedBytes');
            const dbEl = document.getElementById('normalMailRetentionDbBytes');
            const clearEl = document.getElementById('normalMailRetentionClearStatus');
            const errorEl = document.getElementById('normalMailRetentionStatsError');

            if (savedEl) savedEl.textContent = String(savedCount);
            if (cachedEl) cachedEl.textContent = String(cachedBodyCount);
            if (estimatedEl) estimatedEl.textContent = formatStorageBytes(status.estimated_retained_bytes);
            if (dbEl) dbEl.textContent = formatStorageBytes(status.db_file_bytes);
            if (clearEl) clearEl.textContent = `清理状态：${clearStatus.message || clearStatus.state || '普通邮箱本地缓存清理空闲'}`;
            if (errorEl) {
                errorEl.style.display = 'none';
                errorEl.textContent = '';
            }

            if (clearStatus.state === 'running') {
                scheduleNormalMailRetentionStatusPoll();
            } else {
                stopNormalMailRetentionStatusPoll();
            }
        }

        function renderNormalMailRetentionStatusError(message) {
            const errorEl = document.getElementById('normalMailRetentionStatsError');
            if (!errorEl) return;
            errorEl.textContent = message || '加载普通邮箱本地保留统计失败';
            errorEl.style.display = 'block';
        }

        function stopNormalMailRetentionStatusPoll() {
            if (normalMailRetentionStatusPollTimer) {
                window.clearTimeout(normalMailRetentionStatusPollTimer);
                normalMailRetentionStatusPollTimer = null;
            }
            normalMailRetentionStatusPollDelayMs = 0;
        }

        function resetNormalMailRetentionStatusPollDelay() {
            normalMailRetentionStatusPollDelayMs = NORMAL_MAIL_RETENTION_STATUS_INITIAL_POLL_MS;
        }

        function nextNormalMailRetentionStatusPollDelay() {
            if (!normalMailRetentionStatusPollDelayMs) {
                resetNormalMailRetentionStatusPollDelay();
                return normalMailRetentionStatusPollDelayMs;
            }
            const delay = normalMailRetentionStatusPollDelayMs;
            normalMailRetentionStatusPollDelayMs = Math.min(
                NORMAL_MAIL_RETENTION_STATUS_MAX_POLL_MS,
                normalMailRetentionStatusPollDelayMs * 1.5
            );
            return delay;
        }

        function scheduleNormalMailRetentionStatusPoll() {
            if (normalMailRetentionStatusPollTimer) return;
            normalMailRetentionStatusPollTimer = window.setTimeout(async () => {
                normalMailRetentionStatusPollTimer = null;
                await loadNormalMailRetentionStatus({ silent: true });
            }, nextNormalMailRetentionStatusPollDelay());
        }

        async function loadNormalMailRetentionStatus(options = {}) {
            try {
                const response = await fetch('/api/settings/normal-mail-retention/status', { cache: 'no-store' });
                const data = await response.json();
                if (!response.ok || !data.success) {
                    throw new Error(data.error || '加载普通邮箱本地保留统计失败');
                }
                updateNormalMailRetentionStats(data.status || {});
                return data.status || {};
            } catch (error) {
                if (!options.silent) {
                    renderNormalMailRetentionStatusError(error.message || '加载普通邮箱本地保留统计失败');
                }
                return null;
            }
        }

        async function clearNormalMailRetentionCache() {
            const confirmed = await showConfirmModal(
                '确定要清理普通邮箱本地缓存吗？这只会删除本机 SQLite 中保留的普通邮箱列表和正文缓存，不会关闭本地保留开关。',
                { title: '清理普通邮箱本地缓存', confirmText: '确认清理' }
            );
            if (!confirmed) return false;
            try {
                const response = await fetch('/api/settings/normal-mail-retention/clear', { method: 'POST' });
                const data = await response.json();
                if (!response.ok || !data.success) {
                    throw new Error(data.error || '启动普通邮箱本地缓存清理失败');
                }
                if (typeof invalidateNormalMailRetentionCaches === 'function') {
                    invalidateNormalMailRetentionCaches({ resetCurrentView: true });
                }
                resetNormalMailRetentionStatusPollDelay();
                updateNormalMailRetentionStats({
                    ...(lastNormalMailRetentionStatus || {}),
                    clear_status: data.status || { state: 'running', message: '正在清理普通邮箱本地缓存…' }
                });
                showToast(data.already_running ? '普通邮箱本地缓存正在清理中' : '已开始清理普通邮箱本地缓存', 'success');
                scheduleNormalMailRetentionStatusPoll();
                return true;
            } catch (error) {
                renderNormalMailRetentionStatusError(error.message || '启动普通邮箱本地缓存清理失败');
                showToast('启动普通邮箱本地缓存清理失败', 'error');
                return false;
            }
        }


        function getSettingsScrollContainer() {
            return document.querySelector('#settingsModal .settings-modal-body')
                || document.querySelector('#settingsModal .settings-modal-content');
        }

        function populateTimeZoneOptions(selectedTimeZone = getAppTimeZone()) {
            const select = document.getElementById('settingsAppTimezone');
            if (!select) {
                return;
            }

            const browserTimeZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
            const normalizedTimeZone = isValidAppTimeZone(selectedTimeZone)
                ? selectedTimeZone
                : getAppTimeZone();
            const availableTimeZones = getAvailableAppTimeZones();
            if (!availableTimeZones.includes(normalizedTimeZone)) {
                availableTimeZones.unshift(normalizedTimeZone);
            }

            select.innerHTML = '';
            availableTimeZones.forEach(timeZone => {
                const option = document.createElement('option');
                option.value = timeZone;
                option.textContent = timeZone === browserTimeZone
                    ? `${timeZone} (System)`
                    : timeZone;
                option.selected = timeZone === normalizedTimeZone;
                select.appendChild(option);
            });
        }

        // 显示设置模态框
        async function showSettingsModal() {
            ensureSettingsScrollSync();
            showModal('settingsModal');
            scrollSettingsSection('settingsGeneralSection');
            populateTimeZoneOptions(getAppTimeZone());
            await loadSettings();
            scheduleSettingsSidebarSync();
        }

        // 隐藏设置模态框
        function hideSettingsModal() {
            hideModal('settingsModal');
            // 清空密码输入框
            const passwordInput = document.getElementById('settingsPassword');
            if (passwordInput) {
                passwordInput.value = '';
            }
        }

        function updateSettingsSidebarActive(sectionId) {
            document.querySelectorAll('#settingsModal .settings-sidebar-link').forEach(link => {
                link.classList.toggle('is-active', link.dataset.target === sectionId);
            });
        }

        function getSettingsSidebarSectionIds() {
            return Array.from(document.querySelectorAll('#settingsModal .settings-sidebar-link'))
                .map(link => link.dataset.target)
                .filter(Boolean);
        }

        function syncSettingsSidebarActiveByScroll() {
            const scrollContainer = getSettingsScrollContainer();
            if (!scrollContainer) {
                return;
            }

            const sectionIds = getSettingsSidebarSectionIds();
            if (!sectionIds.length) {
                return;
            }

            const modalContent = document.querySelector('#settingsModal .settings-modal-content');
            const header = modalContent?.querySelector('.modal-header');
            const headerHeight = scrollContainer === modalContent && header ? header.offsetHeight : 0;
            const anchorTop = scrollContainer.getBoundingClientRect().top + headerHeight + 28;
            let activeSectionId = sectionIds[0];
            let closestAboveId = '';
            let closestAboveOffset = Number.NEGATIVE_INFINITY;
            let closestBelowId = '';
            let closestBelowOffset = Number.POSITIVE_INFINITY;

            sectionIds.forEach(sectionId => {
                const section = document.getElementById(sectionId);
                if (!section) {
                    return;
                }

                const offset = section.getBoundingClientRect().top - anchorTop;
                if (offset <= 0 && offset > closestAboveOffset) {
                    closestAboveOffset = offset;
                    closestAboveId = sectionId;
                }
                if (offset > 0 && offset < closestBelowOffset) {
                    closestBelowOffset = offset;
                    closestBelowId = sectionId;
                }
            });

            if (closestAboveId) {
                activeSectionId = closestAboveId;
            } else if (closestBelowId) {
                activeSectionId = closestBelowId;
            }

            updateSettingsSidebarActive(activeSectionId);
        }

        function scheduleSettingsSidebarSync() {
            if (settingsScrollSyncFrame) {
                return;
            }

            settingsScrollSyncFrame = window.requestAnimationFrame(() => {
                settingsScrollSyncFrame = 0;
                syncSettingsSidebarActiveByScroll();
            });
        }

        function ensureSettingsScrollSync() {
            if (settingsScrollSyncBound) {
                return;
            }

            const scrollContainer = getSettingsScrollContainer();
            if (!scrollContainer) {
                return;
            }

            scrollContainer.addEventListener('scroll', scheduleSettingsSidebarSync, { passive: true });
            window.addEventListener('resize', scheduleSettingsSidebarSync);
            settingsScrollSyncBound = true;
        }

        function scrollSettingsSection(sectionId, triggerEl = null) {
            const scrollContainer = getSettingsScrollContainer();
            const section = document.getElementById(sectionId);
            if (!scrollContainer || !section) {
                return;
            }

            const modalContent = document.querySelector('#settingsModal .settings-modal-content');
            const header = modalContent.querySelector('.modal-header');
            const headerHeight = scrollContainer === modalContent && header ? header.offsetHeight : 0;
            const sectionTop = section.getBoundingClientRect().top - scrollContainer.getBoundingClientRect().top + scrollContainer.scrollTop;
            const targetTop = Math.max(sectionTop - headerHeight - 18, 0);

            scrollContainer.scrollTo({
                top: targetTop,
                behavior: 'smooth'
            });

            if (triggerEl?.dataset?.target) {
                updateSettingsSidebarActive(triggerEl.dataset.target);
            } else {
                updateSettingsSidebarActive(sectionId);
            }
        }

        // 生成随机对外 API Key
        function generateExternalApiKey() {
            const array = new Uint8Array(16);
            crypto.getRandomValues(array);
            const key = Array.from(array, b => b.toString(16).padStart(2, '0')).join('');
            document.getElementById('settingsExternalApiKey').value = key;
            showToast('已生成随机 API Key，请保存设置', 'success');
        }

        // 切换刷新策略
        function toggleRefreshStrategy() {
            const strategy = document.querySelector('input[name="refreshStrategy"]:checked').value;
            document.getElementById('daysStrategyContainer').style.display = strategy === 'days' ? 'block' : 'none';
            document.getElementById('cronStrategyContainer').style.display = strategy === 'cron' ? 'block' : 'none';
        }

        // 选择 Cron 样例
        async function selectCronExample(cronExpr) {
            document.getElementById('refreshCron').value = cronExpr;
            await validateCronExpression();
        }

        // 验证 Cron 表达式
        async function validateCronExpression() {
            const cronExpr = document.getElementById('refreshCron').value.trim();
            const resultEl = document.getElementById('cronValidationResult');

            if (!cronExpr) {
                resultEl.innerHTML = '';
                resultEl.style.display = 'none';
                return;
            }

            const selectedTimeZone = document.getElementById('settingsAppTimezone')?.value || getAppTimeZone();
            if (!isValidAppTimeZone(selectedTimeZone)) {
                resultEl.style.display = 'block';
                resultEl.innerHTML = `
                    <div style="color: #dc3545;">
                        Invalid time zone
                    </div>
                `;
                return;
            }

            try {
                const response = await fetch('/api/settings/validate-cron', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        cron_expression: cronExpr,
                        time_zone: selectedTimeZone
                    })
                });

                const data = await response.json();

                if (data.success && data.valid) {
                    const previewTimeZone = data.time_zone || selectedTimeZone;
                    const nextRun = new Date(data.next_run).toLocaleString('zh-CN', {
                        timeZone: previewTimeZone,
                        year: 'numeric',
                        month: '2-digit',
                        day: '2-digit',
                        hour: '2-digit',
                        minute: '2-digit'
                    });
                    resultEl.style.display = 'block';
                    resultEl.innerHTML = `
                        <div style="color: #28a745;">
                            ✓ 表达式有效<br>
                            下次执行: ${nextRun}
                        </div>
                    `;
                } else {
                    resultEl.style.display = 'block';
                    const errText = data.error && data.error.message ? data.error.message : (data.error || '表达式无效');
                    resultEl.innerHTML = `
                        <div style="color: #dc3545;">
                            ✗ ${escapeHtml(String(errText))}
                        </div>
                    `;
                }
            } catch (error) {
                resultEl.style.display = 'block';
                resultEl.innerHTML = `
                    <div style="color: #dc3545;">
                        ✗ 验证失败: ${escapeHtml(String(error?.message || error || '未知错误'))}
                    </div>
                `;
            }
        }

        function renderImportTagOptions() {
            const container = document.getElementById('importTagFilterOptions');
            if (!container) return;

            const tags = typeof allTags !== 'undefined' && Array.isArray(allTags) ? allTags : [];
            container.innerHTML = buildTagFilterOptionsHtml(tags, [], 'updateImportTagSummary');
            updateImportTagSummary();
        }

        function updateImportTagSummary() {
            const summaryEl = document.getElementById('importTagFilterTriggerText');
            const countEl = document.getElementById('importTagFilterTriggerCount');
            if (!summaryEl || !countEl) return;

            const container = document.getElementById('importTagFilterOptions');
            const selectedIds = getTagFilterSelectedIds(container);
            const tags = typeof allTags !== 'undefined' && Array.isArray(allTags) ? allTags : [];
            const selectedItems = selectedIds.map(id => tags.find(t => t.id === id)).filter(Boolean);
            updateTagFilterSummaryText(summaryEl, countEl, selectedItems, '未选择标签');
        }

        function toggleImportTagDropdown(event) {
            event?.stopPropagation();
            const dropdown = document.getElementById('importTagFilterDropdown');
            const searchInput = document.getElementById('importTagFilterSearchInput');
            toggleTagFilterDropdownState(dropdown, searchInput, '');
        }

        function filterImportTagOptions(keyword) {
            const container = document.getElementById('importTagFilterOptions');
            filterTagFilterOptions(keyword, container);
        }

        function clearImportTagSelection(event) {
            event?.stopPropagation();
            const dropdown = document.getElementById('importTagFilterDropdown');
            clearTagFilterCheckboxes(dropdown);
            updateImportTagSummary();
        }

        function resetImportDefaults() {
            const remarkInput = document.getElementById('importRemark');
            const statusSelect = document.getElementById('importStatus');
            const forwardInput = document.getElementById('importForwardEnabled');
            const tagDropdown = document.getElementById('importTagFilterDropdown');

            if (remarkInput) remarkInput.value = '';
            if (statusSelect) statusSelect.value = 'active';
            if (forwardInput) forwardInput.checked = false;
            tagDropdown?.classList.remove('open');
            renderImportTagOptions();
        }

        function getImportSelectedTagIds() {
            const container = document.getElementById('importTagFilterOptions');
            return getTagFilterSelectedIds(container);
        }

        // ==================== 编辑账号模态框标签 ====================

        function renderEditTagOptions(selectedTagIds) {
            const container = document.getElementById('editTagFilterOptions');
            if (!container) return;

            const tags = typeof allTags !== 'undefined' && Array.isArray(allTags) ? allTags : [];
            container.innerHTML = buildTagFilterOptionsHtml(tags, selectedTagIds || [], 'updateEditTagSummary');
            updateEditTagSummary();
        }

        function updateEditTagSummary() {
            const summaryEl = document.getElementById('editTagFilterTriggerText');
            const countEl = document.getElementById('editTagFilterTriggerCount');
            if (!summaryEl || !countEl) return;

            const container = document.getElementById('editTagFilterOptions');
            const selectedIds = getTagFilterSelectedIds(container);
            const tags = typeof allTags !== 'undefined' && Array.isArray(allTags) ? allTags : [];
            const selectedItems = selectedIds.map(id => tags.find(t => t.id === id)).filter(Boolean);
            updateTagFilterSummaryText(summaryEl, countEl, selectedItems, '未选择标签');
        }

        function toggleEditTagDropdown(event) {
            event?.stopPropagation();
            const dropdown = document.getElementById('editTagFilterDropdown');
            const searchInput = document.getElementById('editTagFilterSearchInput');
            toggleTagFilterDropdownState(dropdown, searchInput, '');
        }

        function filterEditTagOptions(keyword) {
            const container = document.getElementById('editTagFilterOptions');
            filterTagFilterOptions(keyword, container);
        }

        function clearEditTagSelection(event) {
            event?.stopPropagation();
            const dropdown = document.getElementById('editTagFilterDropdown');
            clearTagFilterCheckboxes(dropdown);
            updateEditTagSummary();
        }

        function getEditSelectedTagIds() {
            const container = document.getElementById('editTagFilterOptions');
            return getTagFilterSelectedIds(container);
        }

        async function loadCloudflareChannelsForImport(forceRefresh = false) {
            const select = document.getElementById('importCloudflareChannelSelect');
            if (!select) return [];
            const channels = typeof loadCloudflareChannelsForTempEmails === 'function'
                ? await loadCloudflareChannelsForTempEmails(forceRefresh)
                : [];
            const enabledChannels = (Array.isArray(channels) ? channels : []).filter(channel => channel.enabled);
            if (!enabledChannels.length) {
                select.innerHTML = '<option value="">请先在设置中配置 Cloudflare 渠道</option>';
                return [];
            }
            const currentValue = select.value;
            select.innerHTML = enabledChannels.map(channel => (
                `<option value="${Number(channel.id)}">${escapeHtml(channel.name || `#${channel.id}`)}</option>`
            )).join('');
            const defaultChannel = enabledChannels.find(channel => channel.is_default) || enabledChannels[0];
            select.value = enabledChannels.some(channel => String(channel.id) === currentValue)
                ? currentValue
                : String(defaultChannel.id);
            return enabledChannels;
        }

        function resetAccountTxtFileState() {
            const fileInput = document.getElementById('accountTxtFile');
            const fileName = document.getElementById('accountTxtFileName');
            const clearButton = document.getElementById('accountTxtFileClear');
            if (fileInput) fileInput.value = '';
            if (fileName) fileName.textContent = '未选择文件';
            if (clearButton) clearButton.hidden = true;
        }

        function decodeAccountTxtFile(arrayBuffer) {
            const bytes = new Uint8Array(arrayBuffer);
            let encoding = 'utf-8';
            if (bytes.length >= 2 && bytes[0] === 0xff && bytes[1] === 0xfe) {
                encoding = 'utf-16le';
            } else if (bytes.length >= 2 && bytes[0] === 0xfe && bytes[1] === 0xff) {
                encoding = 'utf-16be';
            }

            let text = new TextDecoder(encoding).decode(bytes);
            if (encoding === 'utf-8' && text.includes('\ufffd')) {
                try {
                    const gbText = new TextDecoder('gb18030').decode(bytes);
                    if (!gbText.includes('\ufffd')) text = gbText;
                } catch (error) {
                    // Older browsers may not support the GB18030 decoder.
                }
            }
            return text.replace(/^\ufeff/, '');
        }

        async function handleAccountTxtFileChange(event) {
            const file = event?.target?.files?.[0];
            if (!file) return;
            if (!/\.txt$/i.test(file.name)) {
                showToast('请选择 TXT 文本文件', 'error');
                resetAccountTxtFileState();
                return;
            }

            try {
                const text = decodeAccountTxtFile(await file.arrayBuffer());
                const input = document.getElementById('accountInput');
                const fileName = document.getElementById('accountTxtFileName');
                const clearButton = document.getElementById('accountTxtFileClear');
                if (input) {
                    input.value = text;
                    input.focus();
                }
                if (fileName) fileName.textContent = file.name;
                if (clearButton) clearButton.hidden = false;
                updateImportHint();
                showToast(`已读取 ${file.name}`, 'success');
            } catch (error) {
                resetAccountTxtFileState();
                showToast('读取 TXT 文件失败', 'error');
            }
        }

        function clearAccountTxtFile() {
            resetAccountTxtFileState();
            const input = document.getElementById('accountInput');
            if (input) input.value = '';
        }

        function showAddAccountModal() {
            showModal('addAccountModal');
            document.getElementById('accountInput').value = '';
            resetAccountTxtFileState();
            if (document.getElementById('importProviderSelect')) {
                document.getElementById('importProviderSelect').value = 'outlook';
            }
            if (document.getElementById('importAccountType')) {
                document.getElementById('importAccountType').value = 'imap';
            }
            if (document.getElementById('importImapHost')) {
                document.getElementById('importImapHost').value = '';
            }
            if (document.getElementById('importImapPort')) {
                document.getElementById('importImapPort').value = '993';
            }
            if (currentGroupId) {
                document.getElementById('importGroupSelect').value = currentGroupId;
            }
            const cloudflareMode = document.getElementById('importCloudflareImportMode');
            if (cloudflareMode) {
                cloudflareMode.value = 'auto';
            }
            resetImportDefaults();
            updateImportHint();
            loadCloudflareChannelsForImport();
        }

        async function addAccount() {
            const input = document.getElementById('accountInput').value.trim();
            const groupId = parseInt(document.getElementById('importGroupSelect').value);
            const provider = document.getElementById('importProviderSelect')?.value || 'outlook';
            const accountType = document.getElementById('importAccountType')?.value || (provider === 'outlook' ? 'outlook' : 'imap');
            const isTempGroup = isTempImportGroup();
            const tempProvider = isTempGroup ? 'cloudflare' : '';
            const cloudflareMode = document.getElementById('importCloudflareImportMode')?.value || 'auto';
            const isCloudflareAutoImport = isTempGroup && tempProvider === 'cloudflare' && cloudflareMode === 'auto';
            const cloudflareChannelId = document.getElementById('importCloudflareChannelSelect')?.value || '';
            const imapHost = document.getElementById('importImapHost')?.value.trim() || '';
            const imapPort = parseInt(document.getElementById('importImapPort')?.value || '993', 10);
            const forwardEnabled = !!document.getElementById('importForwardEnabled')?.checked;
            const remark = document.getElementById('importRemark')?.value.trim() || '';
            const status = document.getElementById('importStatus')?.value || 'active';
            const tagIds = getImportSelectedTagIds();
            const importButton = document.querySelector('#addAccountModal .btn.btn-primary');

            if (!input && !isCloudflareAutoImport) {
                showToast('请输入账号信息', 'error');
                return;
            }

            if (!isTempGroup && provider === 'custom' && !imapHost) {
                showToast('自定义 IMAP 必须填写服务器地址', 'error');
                return;
            }
            if (isTempGroup && tempProvider === 'cloudflare' && !cloudflareChannelId) {
                showToast('请选择 Cloudflare 渠道', 'error');
                return;
            }

            try {
                if (importButton) {
                    importButton.disabled = true;
                    importButton.textContent = '导入中...';
                }
                let response;
                if (isTempGroup) {
                    const endpoint = isCloudflareAutoImport
                        ? '/api/temp-emails/import-cloudflare-addresses'
                        : '/api/temp-emails/import';
                    const payload = {
                        provider: tempProvider,
                        tag_ids: tagIds
                    };
                    if (!isCloudflareAutoImport) {
                        payload.account_string = input;
                    }
                    if (tempProvider === 'cloudflare') {
                        payload.cloudflare_channel_id = cloudflareChannelId;
                    }

                    // 自动导入支持流式进度
                    if (isCloudflareAutoImport) {
                        payload.stream = true;
                        const progressHint = document.getElementById('importFormatExample');
                        if (progressHint) {
                            progressHint.style.display = '';
                            progressHint.textContent = '正在拉取地址列表...';
                        }

                        response = await fetch(endpoint, {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify(payload)
                        });

                        // 处理 Server-Sent Events 流
                        if (response.headers.get('content-type')?.includes('text/event-stream')) {
                            const reader = response.body.getReader();
                            const decoder = new TextDecoder();
                            let buffer = '';
                            let lastData = null;

                            while (true) {
                                const { done, value } = await reader.read();
                                if (done) break;

                                buffer += decoder.decode(value, { stream: true });
                                const lines = buffer.split('\n\n');
                                buffer = lines.pop() || '';

                                for (const line of lines) {
                                    if (line.startsWith('data: ')) {
                                        try {
                                            const eventData = JSON.parse(line.substring(6));
                                            lastData = eventData;

                                            if (eventData.type === 'progress' && progressHint) {
                                                const percent = eventData.total > 0
                                                    ? Math.round((eventData.imported / eventData.total) * 100)
                                                    : 0;
                                                progressHint.textContent = `导入进度: ${eventData.imported}/${eventData.total} (${percent}%) - 新增 ${eventData.added}，更新 ${eventData.updated}`;
                                            } else if (eventData.type === 'complete') {
                                                if (progressHint) {
                                                    progressHint.textContent = eventData.success
                                                        ? `✅ ${eventData.message || '导入完成'}`
                                                        : `❌ ${eventData.error || '导入失败'}`;
                                                }
                                            }
                                        } catch (e) {
                                            console.error('Parse SSE error:', e);
                                        }
                                    }
                                }
                            }

                            // 使用最后收到的完整数据
                            if (lastData && lastData.type === 'complete') {
                                if (lastData.success) {
                                    showToast(lastData.message, 'success');
                                    hideAddAccountModal();
                                    delete accountsCache[groupId];
                                    await loadGroups();
                                    if (currentGroupId === groupId) await loadAccountsByGroup(groupId);
                                } else {
                                    handleApiError(lastData, '导入临时邮箱失败');
                                }
                                return;
                            }
                        }
                    } else {
                        response = await fetch(endpoint, {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify(payload)
                        });
                    }
                } else {
                    response = await fetch('/api/accounts', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            account_string: input,
                            group_id: groupId,
                            provider,
                            account_type: accountType,
                            imap_host: imapHost,
                            imap_port: Number.isFinite(imapPort) ? imapPort : 993,
                            forward_enabled: forwardEnabled,
                            remark,
                            status,
                            tag_ids: tagIds
                        })
                    });
                }

                const data = await response.json();
                if (data.success) {
                    showToast(data.message, 'success');
                    hideAddAccountModal();
                    delete accountsCache[groupId];
                    await loadGroups();
                    if (isTempGroup) {
                        await loadTempEmails(true);
                    } else {
                        await loadAccountsByGroup(groupId, true);
                    }
                } else {
                    handleApiError(data, '导入失败');
                }
            } catch (error) {
                showToast('导入失败', 'error');
            } finally {
                if (importButton) {
                    importButton.disabled = false;
                    importButton.textContent = '导入';
                }
            }
        }

        async function showEditAccountModal(accountId) {
            try {
                const response = await fetch(`/api/accounts/${accountId}`);
                const data = await response.json();

                if (data.success) {
                    closeAllModals();
                    const acc = data.account;
                    editAccountSecretState.accountId = String(acc.id || '');
                    document.getElementById('editAccountId').value = acc.id;
                    document.getElementById('editEmail').value = acc.email || '';
                    resetEditSecretInput('editPassword', 'revealEditPasswordBtn', !!acc.has_password, acc.password || '', '可选');
                    document.getElementById('editClientId').value = acc.client_id || '';
                    document.getElementById('editAuthorizationType').value = acc.authorizationtype || '';
                    document.getElementById('editRefreshToken').value = acc.refresh_token || '';
                    document.getElementById('editAccountType').value = acc.account_type || 'imap';
                    resetEditSecretInput('editImapPassword', 'revealEditImapPasswordBtn', !!acc.has_imap_password, acc.imap_password || '', '');
                    document.getElementById('editImapHost').value = acc.imap_host || '';
                    document.getElementById('editImapPort').value = acc.imap_port || 993;
                    document.getElementById('editGroupSelect').value = acc.group_id || 1;
                    document.getElementById('editProxyUrl').value = acc.proxy_url || '';
                    document.getElementById('editFallbackProxyUrl1').value = acc.fallback_proxy_url_1 || '';
                    document.getElementById('editFallbackProxyUrl2').value = acc.fallback_proxy_url_2 || '';
                    document.getElementById('editSortOrder').value = Number(acc.sort_order || 0);
                    document.getElementById('editRemark').value = acc.remark || '';
                    document.getElementById('editAliases').value = Array.isArray(acc.aliases) ? acc.aliases.join('\n') : '';
                    document.getElementById('editStatus').value = acc.status || 'active';
                    if (document.getElementById('editForwardEnabled')) {
                        document.getElementById('editForwardEnabled').checked = !!acc.forward_enabled;
                    }
                    if (document.getElementById('editProviderSelect')) {
                        document.getElementById('editProviderSelect').value = acc.provider || (acc.account_type === 'imap' ? 'custom' : 'outlook');
                    }
                    updateEditAccountFields();
                    const accTags = Array.isArray(acc.tags) ? acc.tags.map(t => t.id) : [];
                    renderEditTagOptions(accTags);
                    setModalVisible('editAccountModal', true);
                }
            } catch (error) {
                showToast('加载账号信息失败', 'error');
            }
        }

        async function updateAccount() {
            const accountId = document.getElementById('editAccountId').value;
            const oldGroupId = currentGroupId;
            const newGroupId = parseInt(document.getElementById('editGroupSelect').value);
            const provider = document.getElementById('editProviderSelect')?.value || 'outlook';
            const isOutlook = provider === 'outlook';
            const accountType = document.getElementById('editAccountType')?.value || (isOutlook ? 'outlook' : 'imap');
            const authorizationType = document.getElementById('editAuthorizationType')?.value || '';
            const imapPort = parseInt(document.getElementById('editImapPort')?.value || '993', 10);
            const sortOrder = parseInt(document.getElementById('editSortOrder')?.value || '0', 10);
            const passwordInput = document.getElementById('editPassword');
            const imapPasswordInput = document.getElementById('editImapPassword');
            const imapPasswordValue = imapPasswordInput?.value || '';
            const imapPasswordLockedWithSavedValue = (
                imapPasswordInput?.dataset.secretHasSaved === 'true'
                && imapPasswordInput?.dataset.secretLoaded !== 'true'
            );

            const data = {
                email: document.getElementById('editEmail').value.trim(),
                client_id: document.getElementById('editClientId').value.trim(),
                authorizationtype: isOutlook ? authorizationType : '',
                refresh_token: document.getElementById('editRefreshToken').value.trim(),
                account_type: isOutlook ? 'outlook' : accountType,
                provider,
                imap_host: document.getElementById('editImapHost')?.value.trim() || '',
                imap_port: Number.isFinite(imapPort) ? imapPort : 993,
                group_id: newGroupId,
                proxy_url: document.getElementById('editProxyUrl')?.value.trim() || '',
                fallback_proxy_url_1: document.getElementById('editFallbackProxyUrl1')?.value.trim() || '',
                fallback_proxy_url_2: document.getElementById('editFallbackProxyUrl2')?.value.trim() || '',
                sort_order: Number.isFinite(sortOrder) ? Math.max(0, sortOrder) : 0,
                remark: document.getElementById('editRemark').value.trim(),
                aliases: document.getElementById('editAliases')?.value
                    .split('\n')
                    .map(item => item.trim())
                    .filter(Boolean),
                status: document.getElementById('editStatus').value,
                forward_enabled: !!document.getElementById('editForwardEnabled')?.checked,
                tag_ids: getEditSelectedTagIds()
            };
            if (shouldSubmitSecretInput(passwordInput)) {
                data.password = passwordInput.value;
            }
            if (shouldSubmitSecretInput(imapPasswordInput)) {
                data.imap_password = imapPasswordValue;
            }

            if (isOutlook) {
                if (!data.email || !data.client_id || !data.refresh_token) {
                    showToast('邮箱、Client ID 和 Refresh Token 不能为空', 'error');
                    return;
                }
            } else {
                if (!data.email || (!imapPasswordValue && !imapPasswordLockedWithSavedValue)) {
                    showToast(`邮箱和${accountType === 'pop3' ? 'POP3 授权码' : 'IMAP 密码'}不能为空`, 'error');
                    return;
                }
                if (provider === 'custom' && !data.imap_host) {
                    showToast('自定义 IMAP 必须填写服务器地址', 'error');
                    return;
                }
            }
            if (!Number.isFinite(sortOrder) || sortOrder < 0) {
                showToast('排序值不能小于 0', 'error');
                return;
            }

            try {
                const response = await fetch(`/api/accounts/${accountId}`, {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(data)
                });

                const result = await response.json();
                if (result.success) {
                    showToast(result.message, 'success');
                    hideEditAccountModal();
                    delete accountsCache[oldGroupId];
                    if (oldGroupId !== newGroupId) {
                        delete accountsCache[newGroupId];
                    }
                    loadGroups();
                    if (currentGroupId) {
                        loadAccountsByGroup(currentGroupId, true);
                    }
                } else {
                    handleApiError(result, '更新失败');
                }
            } catch (error) {
                showToast('更新失败', 'error');
            }
        }

        function setCloudflareChannelFormMode(isEditing) {
            const saveBtn = document.getElementById('saveCloudflareChannelBtn');
            const resetBtn = document.getElementById('resetCloudflareChannelBtn');
            const deleteBtn = document.getElementById('deleteCloudflareChannelBtn');
            const testBtn = document.getElementById('testCloudflareChannelBtn');
            const testResult = document.getElementById('cloudflareChannelTestResult');
            if (saveBtn) saveBtn.textContent = isEditing ? '保存渠道' : '创建渠道';
            if (resetBtn) resetBtn.textContent = isEditing ? '新建渠道' : '清空表单';
            if (deleteBtn) deleteBtn.style.display = isEditing ? '' : 'none';
            if (testBtn) testBtn.style.display = isEditing ? '' : 'none';
            if (testResult) testResult.style.display = 'none';
        }

        function resetCloudflareChannelForm() {
            const idInput = document.getElementById('settingsCloudflareChannelId');
            if (!idInput) return;
            idInput.value = '';
            document.getElementById('settingsCloudflareChannelName').value = '';
            document.getElementById('settingsCloudflareWorkerDomain').value = '';
            document.getElementById('settingsCloudflareEmailDomains').value = '';
            document.getElementById('settingsCloudflareAdminPassword').value = '';
            document.getElementById('settingsCloudflareAdminPassword').placeholder = '对应 Cloudflare Temp Email 的 ADMIN_PASSWORD';
            document.getElementById('settingsCloudflareEnabled').checked = true;
            document.getElementById('settingsCloudflareDefault').checked = cloudflareSettingsChannels.length === 0;
            setCloudflareChannelFormMode(false);
        }

        function renderCloudflareChannelsForSettings() {
            const list = document.getElementById('settingsCloudflareChannelList');
            if (!list) return;
            if (!cloudflareSettingsChannels.length) {
                list.innerHTML = '<div class="form-hint">暂无 Cloudflare 渠道</div>';
                return;
            }
            list.innerHTML = cloudflareSettingsChannels.map(channel => `
                <div class="cloudflare-channel-row">
                    <div>
                        <div class="cloudflare-channel-row-title">${escapeHtml(channel.name || `#${channel.id}`)}</div>
                        <div class="cloudflare-channel-row-meta">
                            <span class="cloudflare-channel-pill">${escapeHtml(channel.worker_domain || '未配置 Worker')}</span>
                            <span class="cloudflare-channel-pill">${escapeHtml((channel.email_domains || []).join(', ') || '未配置域名')}</span>
                            <span class="cloudflare-channel-pill">${channel.enabled ? '启用' : '停用'}</span>
                            ${channel.is_default ? '<span class="cloudflare-channel-pill">默认</span>' : ''}
                            <span class="cloudflare-channel-pill">${Number(channel.reference_count || 0)} 个邮箱</span>
                        </div>
                    </div>
                    <button class="btn btn-secondary" type="button" onclick="editCloudflareChannel(${Number(channel.id)})">编辑</button>
                </div>
            `).join('');
        }

        async function loadCloudflareChannelsForSettings() {
            const list = document.getElementById('settingsCloudflareChannelList');
            if (list) list.innerHTML = '<div class="form-hint">加载中...</div>';
            try {
                const response = await fetch('/api/cloudflare/channels');
                const data = await response.json();
                cloudflareSettingsChannels = data.success && Array.isArray(data.channels) ? data.channels : [];
                renderCloudflareChannelsForSettings();
                resetCloudflareChannelForm();
            } catch (error) {
                cloudflareSettingsChannels = [];
                if (list) list.innerHTML = '<div class="form-hint">加载失败</div>';
            }
        }

        function editCloudflareChannel(channelId) {
            const channel = cloudflareSettingsChannels.find(item => Number(item.id) === Number(channelId));
            if (!channel) return;
            document.getElementById('settingsCloudflareChannelId').value = String(channel.id);
            document.getElementById('settingsCloudflareChannelName').value = channel.name || '';
            document.getElementById('settingsCloudflareWorkerDomain').value = channel.worker_domain || '';
            document.getElementById('settingsCloudflareEmailDomains').value = (channel.email_domains || []).join(', ');
            document.getElementById('settingsCloudflareAdminPassword').value = '';
            document.getElementById('settingsCloudflareAdminPassword').placeholder = channel.admin_password_configured ? '已保存，留空不修改' : '对应 Cloudflare Temp Email 的 ADMIN_PASSWORD';
            document.getElementById('settingsCloudflareEnabled').checked = !!channel.enabled;
            document.getElementById('settingsCloudflareDefault').checked = !!channel.is_default;
            setCloudflareChannelFormMode(true);
        }

        async function testCloudflareChannelConnection() {
            const channelId = document.getElementById('settingsCloudflareChannelId')?.value || '';
            if (!channelId) {
                showToast('请先选择要测试的渠道', 'error');
                return;
            }

            const btn = document.getElementById('testCloudflareChannelBtn');
            const resultContainer = document.getElementById('cloudflareChannelTestResult');
            const resultText = document.getElementById('cloudflareChannelTestResultText');
            const originalText = btn?.textContent || '';

            if (btn) {
                btn.disabled = true;
                btn.textContent = '测试中...';
            }
            if (resultContainer) {
                resultContainer.style.display = '';
            }
            if (resultText) {
                resultText.textContent = '正在测试 Cloudflare 管理员 API 连接...';
                resultText.className = 'form-hint';
            }

            try {
                const response = await fetch(`/api/cloudflare/channels/${encodeURIComponent(channelId)}/test`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' }
                });
                const data = await response.json();

                if (resultText) {
                    let html = `<strong>${escapeHtml(data.message || '测试完成')}</strong><br><br>`;
                    if (data.tests && Array.isArray(data.tests)) {
                        html += '<ul style="margin: 0; padding-left: 20px;">';
                        for (const test of data.tests) {
                            const icon = test.success ? '✅' : '❌';
                            html += `<li>${icon} ${escapeHtml(test.test)}`;
                            if (test.success) {
                                if (test.domains) {
                                    html += `: ${test.domains.length} 个域名`;
                                    if (test.domains.length > 0) {
                                        html += ` (${test.domains.slice(0, 3).map(d => escapeHtml(d)).join(', ')}${test.domains.length > 3 ? '...' : ''})`;
                                    }
                                } else if (test.count !== undefined) {
                                    html += `: 总计 ${test.count} 条记录`;
                                }
                            } else if (test.error) {
                                html += `: ${escapeHtml(test.error)}`;
                            }
                            html += '</li>';
                        }
                        html += '</ul>';
                    }
                    resultText.innerHTML = html;
                    resultText.className = data.success ? 'form-hint success-text' : 'form-hint error-text';
                }

                if (data.success) {
                    showToast('连接测试通过', 'success');
                } else {
                    showToast(data.message || '连接测试失败', 'error');
                }
            } catch (error) {
                if (resultText) {
                    resultText.textContent = `测试失败: ${error.message}`;
                    resultText.className = 'form-hint error-text';
                }
                showToast('测试连接失败', 'error');
            } finally {
                if (btn) {
                    btn.disabled = false;
                    btn.textContent = originalText;
                }
            }
        }

        async function saveCloudflareChannel() {
            const channelId = document.getElementById('settingsCloudflareChannelId')?.value || '';
            const payload = {
                name: document.getElementById('settingsCloudflareChannelName')?.value.trim() || '',
                worker_domain: document.getElementById('settingsCloudflareWorkerDomain')?.value.trim() || '',
                email_domains: document.getElementById('settingsCloudflareEmailDomains')?.value.trim() || '',
                admin_password: document.getElementById('settingsCloudflareAdminPassword')?.value.trim() || '',
                enabled: !!document.getElementById('settingsCloudflareEnabled')?.checked,
                is_default: !!document.getElementById('settingsCloudflareDefault')?.checked
            };
            if (!payload.name || !payload.worker_domain) {
                showToast('请填写渠道名称和 Worker 域名', 'error');
                return;
            }
            if (!channelId && !payload.admin_password) {
                showToast('新建渠道必须填写管理员密码', 'error');
                return;
            }
            try {
                const response = await fetch(channelId ? `/api/cloudflare/channels/${encodeURIComponent(channelId)}` : '/api/cloudflare/channels', {
                    method: channelId ? 'PUT' : 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });
                const data = await response.json();
                if (!data.success) {
                    handleApiError(data, '保存 Cloudflare 渠道失败');
                    return;
                }
                showToast(data.message || 'Cloudflare 渠道已保存', 'success');
                delete accountsCache.cloudflareChannels;
                delete accountsCache.temp;
                await loadCloudflareChannelsForSettings();
                if (currentGroupId) loadTempEmails(true);
            } catch (error) {
                showToast('保存 Cloudflare 渠道失败', 'error');
            }
        }

        async function deleteCloudflareChannel() {
            const channelId = document.getElementById('settingsCloudflareChannelId')?.value || '';
            if (!channelId) return;
            if (!(await showConfirmModal('确定要删除这个 Cloudflare 渠道吗？', { title: '删除渠道', confirmText: '确认删除' }))) {
                return;
            }
            try {
                const response = await fetch(`/api/cloudflare/channels/${encodeURIComponent(channelId)}`, { method: 'DELETE' });
                const data = await response.json();
                if (!data.success) {
                    handleApiError(data, '删除 Cloudflare 渠道失败');
                    return;
                }
                showToast(data.message || 'Cloudflare 渠道已删除', 'success');
                delete accountsCache.cloudflareChannels;
                delete accountsCache.temp;
                await loadCloudflareChannelsForSettings();
                if (currentGroupId) loadTempEmails(true);
            } catch (error) {
                showToast('删除 Cloudflare 渠道失败', 'error');
            }
        }

        async function testCloudflareAiUsernames() {
            const resultEl = document.getElementById('settingsCloudflareAiTestResult');
            const btn = document.getElementById('testCloudflareAiBtn');
            const originalText = btn?.textContent || '';
            const apiKey = document.getElementById('settingsCloudflareAiApiKey')?.value.trim() || '';
            const count = parseInt(document.getElementById('settingsCloudflareAiTestCount')?.value || '5', 10);
            const body = {
                api_url: document.getElementById('settingsCloudflareAiApiUrl')?.value.trim() || '',
                model: document.getElementById('settingsCloudflareAiModel')?.value.trim() || '',
                prompt: document.getElementById('settingsCloudflareAiPrompt')?.value.trim() || '',
                count: Number.isNaN(count) ? 5 : count
            };
            if (apiKey) {
                body.api_key = apiKey;
            }

            if (btn) {
                btn.disabled = true;
                btn.textContent = '测试中...';
            }
            if (resultEl) {
                resultEl.textContent = '测试中...';
            }

            try {
                const response = await fetch('/api/cloudflare/ai-usernames/test', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body)
                });
                const data = await response.json();
                if (!data.success) {
                    handleApiError(data, 'AI 用户名测试失败');
                    if (resultEl) resultEl.textContent = data.error || '测试失败';
                    return;
                }
                const usernames = Array.isArray(data.usernames) ? data.usernames : [];
                if (resultEl) {
                    resultEl.textContent = usernames.length ? usernames.join(', ') : '未返回可用用户名';
                }
                showToast('AI 用户名测试完成', 'success');
            } catch (error) {
                showToast('AI 用户名测试失败', 'error');
                if (resultEl) resultEl.textContent = '测试失败';
            } finally {
                if (btn) {
                    btn.disabled = false;
                    btn.textContent = originalText;
                }
            }
        }

        async function loadSettings() {
            try {
                const response = await fetch('/api/settings');
                const data = await response.json();

                if (data.success) {
                    const appTimeZone = data.settings.app_timezone || getAppTimeZone();
                    setAppTimeZone(appTimeZone);
                    populateTimeZoneOptions(appTimeZone);
                    document.getElementById('settingsExternalApiKey').value = data.settings.external_api_key || '';
                    document.getElementById('settingsCloudflareAiEnabled').checked = String(data.settings.cloudflare_ai_username_enabled) === 'true';
                    document.getElementById('settingsCloudflareAiApiUrl').value = data.settings.cloudflare_ai_username_api_url || '';
                    document.getElementById('settingsCloudflareAiModel').value = data.settings.cloudflare_ai_username_model || '';
                    document.getElementById('settingsCloudflareAiApiKey').value = '';
                    document.getElementById('settingsCloudflareAiApiKey').placeholder = data.settings.cloudflare_ai_username_api_key_configured ? '已保存，留空不修改' : '输入 AI API Key';
                    document.getElementById('settingsCloudflareAiApiKeyHint').textContent = data.settings.cloudflare_ai_username_api_key_configured ? '已配置' : '未配置';
                    document.getElementById('settingsCloudflareAiClearApiKey').checked = false;
                    document.getElementById('settingsCloudflareAiPrompt').value = data.settings.cloudflare_ai_username_prompt || '';
                    document.getElementById('settingsCloudflareAiTestResult').textContent = '未测试';
                    document.getElementById('settingsAppTimezone').value = appTimeZone;
                    document.getElementById('settingsPassword').value = '';
                    const currentPasswordInput = document.getElementById('settingsCurrentPassword');
                    if (currentPasswordInput) currentPasswordInput.value = '';

                    document.getElementById('refreshIntervalDays').value = data.settings.refresh_interval_days || '30';
                    document.getElementById('refreshDelaySeconds').value = data.settings.refresh_delay_seconds || '5';
                    const refreshConcurrencyInput = document.getElementById('refreshConcurrency');
                    if (refreshConcurrencyInput) refreshConcurrencyInput.value = data.settings.refresh_concurrency || '8';
                    const verifyConcurrencyInput = document.getElementById('verifyConcurrency');
                    if (verifyConcurrencyInput) verifyConcurrencyInput.value = data.settings.verify_concurrency || '8';
                    const skipRecentDaysInput = document.getElementById('refreshSkipRecentDays');
                    if (skipRecentDaysInput) skipRecentDaysInput.value = data.settings.refresh_skip_recent_days || '0';
                    document.getElementById('refreshCron').value = data.settings.refresh_cron || '0 2 * * *';
                    document.getElementById('enableScheduledRefresh').checked = data.settings.enable_scheduled_refresh !== 'false';
                    document.getElementById('settingsShowAccountCreatedAt').checked = String(data.settings.show_account_created_at) !== 'false';
                    document.getElementById('settingsShowAccountSortOrder').checked = String(data.settings.show_account_sort_order) === 'true';
                    document.getElementById('settingsShowGroupId').checked = String(data.settings.show_group_id) !== 'false';
                    const retentionEnabled = parseSettingsBoolean(data.settings.normal_mail_local_retention_enabled);
                    document.getElementById('normalMailLocalRetentionEnabled').checked = retentionEnabled;
                    setNormalMailLocalRetentionEnabled(retentionEnabled);
                    const useCron = data.settings.use_cron_schedule === 'true';
                    document.querySelector('input[name="refreshStrategy"][value="' + (useCron ? 'cron' : 'days') + '"]').checked = true;
                    toggleRefreshStrategy();
                    await loadCloudflareChannelsForSettings();
                    await loadNormalMailRetentionStatus();
                }
            } catch (error) {
                showToast('加载设置失败', 'error');
            }
        }

        async function saveSettings() {
            const password = document.getElementById('settingsPassword').value;
            const currentPassword = document.getElementById('settingsCurrentPassword')?.value || '';
            const externalApiKey = document.getElementById('settingsExternalApiKey').value.trim();
            const refreshDays = document.getElementById('refreshIntervalDays').value;
            const refreshDelay = document.getElementById('refreshDelaySeconds').value;
            const refreshConcurrencyRaw = document.getElementById('refreshConcurrency')?.value ?? '8';
            const verifyConcurrencyRaw = document.getElementById('verifyConcurrency')?.value ?? '8';
            const refreshSkipRecentDaysRaw = document.getElementById('refreshSkipRecentDays')?.value ?? '0';
            const refreshCron = document.getElementById('refreshCron').value.trim();
            const appTimeZone = document.getElementById('settingsAppTimezone').value.trim();
            const strategy = document.querySelector('input[name="refreshStrategy"]:checked').value;
            const enableScheduled = document.getElementById('enableScheduledRefresh').checked;
            const showAccountCreatedAt = !!document.getElementById('settingsShowAccountCreatedAt')?.checked;
            const showAccountSortOrder = !!document.getElementById('settingsShowAccountSortOrder')?.checked;
            const showGroupId = !!document.getElementById('settingsShowGroupId')?.checked;
            const normalMailLocalRetentionEnabled = !!document.getElementById('normalMailLocalRetentionEnabled')?.checked;
            const settings = {};

            if (password) {
                if (!currentPassword) {
                    showToast('修改登录密码需要输入当前密码', 'error');
                    return;
                }
                if (password.length < 8) {
                    showToast('新登录密码长度至少为 8 位', 'error');
                    return;
                }
                settings.login_password = password;
                settings.current_login_password = currentPassword;
            }

            settings.external_api_key = externalApiKey;
            settings.cloudflare_ai_username_enabled = !!document.getElementById('settingsCloudflareAiEnabled')?.checked;
            settings.cloudflare_ai_username_api_url = document.getElementById('settingsCloudflareAiApiUrl')?.value.trim() || '';
            settings.cloudflare_ai_username_model = document.getElementById('settingsCloudflareAiModel')?.value.trim() || '';
            settings.cloudflare_ai_username_prompt = document.getElementById('settingsCloudflareAiPrompt')?.value.trim() || '';
            const cloudflareAiApiKey = document.getElementById('settingsCloudflareAiApiKey')?.value.trim() || '';
            if (cloudflareAiApiKey) {
                settings.cloudflare_ai_username_api_key = cloudflareAiApiKey;
            }
            if (document.getElementById('settingsCloudflareAiClearApiKey')?.checked) {
                settings.cloudflare_ai_username_clear_api_key = true;
            }

            const days = parseInt(refreshDays, 10);
            const delay = parseInt(refreshDelay, 10);
            const refreshConcurrency = parseInt(refreshConcurrencyRaw, 10);
            const verifyConcurrency = parseInt(verifyConcurrencyRaw, 10);
            const skipRecentDays = parseInt(refreshSkipRecentDaysRaw, 10);
            if (Number.isNaN(days) || days < 1 || days > 90) {
                showToast('刷新周期必须在 1-90 天之间', 'error');
                return;
            }
            if (Number.isNaN(delay) || delay < 0 || delay > 60) {
                showToast('刷新间隔必须在 0-60 秒之间', 'error');
                return;
            }
            if (Number.isNaN(refreshConcurrency) || refreshConcurrency < 1 || refreshConcurrency > 16) {
                showToast('Token 刷新并发数必须在 1-16 之间', 'error');
                return;
            }
            if (Number.isNaN(verifyConcurrency) || verifyConcurrency < 1 || verifyConcurrency > 16) {
                showToast('批量验活并发数必须在 1-16 之间', 'error');
                return;
            }
            if (Number.isNaN(skipRecentDays) || skipRecentDays < 0 || skipRecentDays > 90) {
                showToast('跳过近期已刷新天数必须在 0-90 天之间', 'error');
                return;
            }
            settings.refresh_concurrency = refreshConcurrency;
            settings.verify_concurrency = verifyConcurrency;
            settings.refresh_skip_recent_days = skipRecentDays;
            if (!isValidAppTimeZone(appTimeZone)) {
                showToast('Invalid time zone', 'error');
                return;
            }
            settings.refresh_interval_days = days;
            settings.refresh_delay_seconds = delay;
            settings.use_cron_schedule = strategy === 'cron';
            settings.enable_scheduled_refresh = enableScheduled;
            settings.app_timezone = appTimeZone;
            settings.show_account_created_at = showAccountCreatedAt;
            settings.show_account_sort_order = showAccountSortOrder;
            settings.show_group_id = showGroupId;
            settings.normal_mail_local_retention_enabled = normalMailLocalRetentionEnabled;
            if (strategy === 'cron') {
                if (!refreshCron) {
                    showToast('请输入 Cron 表达式', 'error');
                    return;
                }
                settings.refresh_cron = refreshCron;
            }

            const savedMessageCount = Number(lastNormalMailRetentionStatus?.saved_message_count || 0);
            const wasRetentionEnabled = isNormalMailLocalRetentionEnabled();
            let shouldClearNormalMailRetentionCache = false;
            if (wasRetentionEnabled && !normalMailLocalRetentionEnabled && savedMessageCount > 0) {
                const confirmed = await showConfirmModal(
                    '关闭普通邮箱本地保留将清理已保存的普通邮箱本地缓存数据。此操作不可恢复，是否继续？',
                    { title: '关闭普通邮箱本地保留', confirmText: '确认关闭并清理' }
                );
                if (!confirmed) {
                    const switchEl = document.getElementById('normalMailLocalRetentionEnabled');
                    if (switchEl) switchEl.checked = true;
                    return;
                }
                shouldClearNormalMailRetentionCache = true;
            }

            let data;
            try {
                const response = await fetch('/api/settings', {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(settings)
                });

                data = await response.json();
            } catch (error) {
                showToast('保存设置失败', 'error');
                return;
            }

            if (!data.success) {
                handleApiError(data, '保存设置失败');
                return;
            }

            setAppTimeZone(appTimeZone);
            setShowAccountCreatedAt(showAccountCreatedAt);
            setShowAccountSortOrder(showAccountSortOrder);
            setShowGroupId(showGroupId);
            setNormalMailLocalRetentionEnabled(normalMailLocalRetentionEnabled);
            if (wasRetentionEnabled && !normalMailLocalRetentionEnabled
                && typeof invalidateNormalMailRetentionCaches === 'function') {
                invalidateNormalMailRetentionCaches({ resetCurrentView: true });
            }
            if (shouldClearNormalMailRetentionCache) {
                try {
                    const clearResponse = await fetch('/api/settings/normal-mail-retention/clear', { method: 'POST' });
                    const clearData = await clearResponse.json();
                    if (!clearResponse.ok || !clearData.success) {
                        throw new Error(clearData.error || '启动普通邮箱本地缓存清理失败');
                    }
                    if (typeof invalidateNormalMailRetentionCaches === 'function') {
                        invalidateNormalMailRetentionCaches({ resetCurrentView: true });
                    }
                    resetNormalMailRetentionStatusPollDelay();
                    updateNormalMailRetentionStats({
                        ...(lastNormalMailRetentionStatus || {}),
                        clear_status: clearData.status || { state: 'running', message: '正在清理普通邮箱本地缓存…' }
                    });
                    scheduleNormalMailRetentionStatusPoll();
                } catch (error) {
                    showToast('设置已保存，但启动普通邮箱本地缓存清理失败', 'warning');
                }
            } else {
                await loadNormalMailRetentionStatus({ silent: true });
            }
            try {
                await loadGroups();
                await refreshVisibleAccountList(false);
            } catch (error) {
                showToast('设置已保存，但列表刷新失败，请刷新页面', 'warning');
                hideSettingsModal();
                return;
            }

            document.getElementById('settingsPassword').value = '';
            const currentPasswordInput = document.getElementById('settingsCurrentPassword');
            if (currentPasswordInput) currentPasswordInput.value = '';

            if (password) {
                showToast('登录密码已更新，其他已登录设备需要重新登录', 'success');
            } else {
                showToast('时间展示已生效，定时任务重启后生效', 'success');
            }
            hideSettingsModal();
        }

        function formatRelativeTime(timestamp) {
            if (!timestamp) return '从未刷新';

            const now = new Date();
            let dateStr = timestamp;
            if (typeof dateStr === 'string' && !dateStr.includes('Z') && !dateStr.includes('+') && !dateStr.includes('-', 10)) {
                dateStr = dateStr + 'Z';
            }
            const past = new Date(dateStr);
            const diffMs = now - past;
            const diffMins = Math.floor(diffMs / 60000);
            const diffHours = Math.floor(diffMs / 3600000);
            const diffDays = Math.floor(diffMs / 86400000);

            if (diffMins < 1) return '刚刚';
            if (diffMins < 60) return `${diffMins} 分钟前`;
            if (diffHours < 24) return `${diffHours} 小时前`;
            if (diffDays < 30) return `${diffDays} 天前`;
            return `${Math.floor(diffDays / 30)} 月前`;
        }
