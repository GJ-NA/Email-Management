        /* global accountPaginationState, accountsCache, appendRefreshRuntimeLog, clearEmailSelection, closeModal, copyTextToClipboard, currentAccount, currentAccountListSource, currentEmailDetail, currentGroupId, deleteAccount, getSelectedForwardChannels, handleApiError, hideModal, invalidateAccountCaches, isTempEmailGroup, loadAccountsByGroup, loadGroups, loadTags, refreshVisibleAccountList, renderEmailList, selectedEmailIds, setModalVisible, showModal, showToast, startRefreshRuntimeLogSession, startSelectedAccountExport, updateBatchActionBar */

        // ==================== 批量操作 ====================

        let accountSelectionMode = false;
        let accountSelectionAnchorId = null;
        let accountSelectionDragState = null;
        let accountSelectionSuppressClickUntil = 0;
        const accountBatchProgressState = {
            active: false,
            kind: '',
            label: '',
            status: 'idle',
            total: 0,
            completed: 0,
            success: 0,
            failed: 0,
            skipped: 0,
            networkErrors: 0,
            phase: '',
            recheckTotal: 0,
            recheckCompleted: 0,
            currentEmail: '',
            stopUrl: '',
            stopRequested: false,
            source: null,
        };

        function renderAccountBatchProgress() {
            const container = document.getElementById('accountBatchStatusProgress');
            const label = document.getElementById('accountBatchProgressLabel');
            const count = document.getElementById('accountBatchProgressCount');
            const bar = document.getElementById('accountBatchProgressBar');
            const detail = document.getElementById('accountBatchProgressDetail');

            const total = Math.max(0, Number(accountBatchProgressState.total) || 0);
            const completed = Math.min(
                total || Number.MAX_SAFE_INTEGER,
                Math.max(0, Number(accountBatchProgressState.completed) || 0),
            );
            const percentage = total > 0 ? Math.min(100, Math.round((completed / total) * 100)) : 0;
            const statusText = accountBatchProgressState.status === 'completed'
                ? `${accountBatchProgressState.label || '任务'}已完成`
                : accountBatchProgressState.status === 'stopped'
                    ? `${accountBatchProgressState.label || '任务'}已停止`
                    : accountBatchProgressState.status === 'error'
                        ? `${accountBatchProgressState.label || '任务'}失败`
                        : accountBatchProgressState.stopRequested
                            ? '正在停止...'
                            : accountBatchProgressState.phase === 'rechecking'
                                ? `低并发复核网络异常 (${accountBatchProgressState.recheckCompleted}/${accountBatchProgressState.recheckTotal})`
                                : `${accountBatchProgressState.label || '处理中'}中`;

            const statsParts = [];
            if (accountBatchProgressState.kind === 'verify') {
                statsParts.push(`有效 ${accountBatchProgressState.success}`);
                const permanentFailed = Math.max(0, accountBatchProgressState.failed - accountBatchProgressState.networkErrors);
                if (permanentFailed > 0 || accountBatchProgressState.networkErrors === 0) {
                    statsParts.push(`失效 ${permanentFailed}`);
                }
                if (accountBatchProgressState.networkErrors > 0) {
                    statsParts.push(`网络异常 ${accountBatchProgressState.networkErrors}`);
                }
            } else {
                statsParts.push(`成功 ${accountBatchProgressState.success}`);
                statsParts.push(`失败 ${accountBatchProgressState.failed}`);
                if (accountBatchProgressState.skipped > 0) {
                    statsParts.push(`跳过 ${accountBatchProgressState.skipped}`);
                }
            }

            const detailParts = [];
            if (accountBatchProgressState.currentEmail) {
                detailParts.push(accountBatchProgressState.currentEmail);
            }
            if (accountBatchProgressState.success || accountBatchProgressState.failed || accountBatchProgressState.skipped) {
                detailParts.push(...statsParts);
            }

            if (container && label && count && bar && detail) {
                label.textContent = statusText;
                count.textContent = `${completed} / ${total}`;
                bar.style.width = `${percentage}%`;
                bar.parentElement?.setAttribute('aria-valuenow', String(percentage));
                detail.textContent = detailParts.join(' · ');
                container.hidden = !accountBatchProgressState.kind;
            }

            // 同步更新账号列表上方显式常驻实时进度条
            const liveBar = document.getElementById('accountLiveTaskBar');
            if (liveBar) {
                const visible = Boolean(accountBatchProgressState.kind);
                liveBar.hidden = !visible;
                liveBar.dataset.status = accountBatchProgressState.status || 'idle';
                const liveTitle = document.getElementById('accountLiveTaskTitle');
                const liveCount = document.getElementById('accountLiveTaskCount');
                const liveFill = document.getElementById('accountLiveTaskFill');
                const liveStats = document.getElementById('accountLiveTaskStats');
                const liveEmail = document.getElementById('accountLiveTaskEmail');
                const liveStopBtn = document.getElementById('accountLiveTaskStopBtn');
                const liveCloseBtn = document.getElementById('accountLiveTaskCloseBtn');

                if (liveTitle) liveTitle.textContent = statusText;
                if (liveCount) liveCount.textContent = `${completed} / ${total} · ${percentage}%`;
                if (liveFill) {
                    liveFill.style.width = `${percentage}%`;
                    liveFill.parentElement?.setAttribute('aria-valuenow', String(percentage));
                }
                if (liveStats) liveStats.textContent = statsParts.join(' · ');
                if (liveEmail) {
                    liveEmail.textContent = accountBatchProgressState.currentEmail || '';
                    liveEmail.title = accountBatchProgressState.currentEmail || '';
                }
                if (liveStopBtn) {
                    liveStopBtn.hidden = !accountBatchProgressState.active;
                    liveStopBtn.disabled = !accountBatchProgressState.active || accountBatchProgressState.stopRequested;
                    liveStopBtn.textContent = accountBatchProgressState.stopRequested ? '停止中...' : '停止';
                }
                if (liveCloseBtn) {
                    liveCloseBtn.hidden = accountBatchProgressState.active;
                }
            }

            const buttonId = accountBatchProgressState.kind === 'verify'
                ? 'batchVerifyAccountsBtn'
                : 'batchRefreshTokensBtn';
            const button = document.getElementById(buttonId);
            if (button && accountBatchProgressState.active) {
                setAccountBatchButtonLabel(
                    button,
                    `${accountBatchProgressState.label || '处理中'} ${completed}/${total}`,
                );
            }
        }

        function startAccountBatchProgress(kind, total, label) {
            if (accountBatchProgressState.source) {
                accountBatchProgressState.source.close();
            }
            Object.assign(accountBatchProgressState, {
                active: true,
                kind: kind || '',
                label: label || '处理中',
                status: 'running',
                total: Math.max(0, Number(total) || 0),
                completed: 0,
                success: 0,
                failed: 0,
                skipped: 0,
                networkErrors: 0,
                phase: '',
                recheckTotal: 0,
                recheckCompleted: 0,
                currentEmail: '',
                stopUrl: '',
                stopRequested: false,
                source: null,
            });
            renderAccountBatchProgress();
        }

        function setAccountBatchStopUrl(stopUrl) {
            accountBatchProgressState.stopUrl = String(stopUrl || '').trim();
            renderAccountBatchProgress();
        }

        async function stopActiveAccountBatchTask() {
            if (!accountBatchProgressState.active || accountBatchProgressState.stopRequested) {
                return;
            }
            const stopEndpoint = accountBatchProgressState.kind === 'verify'
                ? accountBatchProgressState.stopUrl
                : '/api/accounts/stop-full-refresh';
            if (!stopEndpoint) {
                showToast('当前任务暂不支持停止', 'warning');
                return;
            }

            accountBatchProgressState.stopRequested = true;
            renderAccountBatchProgress();

            try {
                const response = await fetch(stopEndpoint, { method: 'POST' });
                const data = await response.json().catch(() => ({}));
                if (!response.ok || data.success === false) {
                    accountBatchProgressState.stopRequested = false;
                    renderAccountBatchProgress();
                    showToast(data.error || data.message || '停止任务失败', 'error');
                    return;
                }
                showToast(data.message || '已请求停止，等待当前进行中的账号完成', 'warning');
            } catch (error) {
                accountBatchProgressState.stopRequested = false;
                renderAccountBatchProgress();
                showToast('停止请求失败，请重试', 'error');
            }
        }

        function updateAccountBatchProgress(data = {}) {
            const total = Number(data.total);
            const completed = Number(data.processed_count ?? data.completed);
            if (Number.isFinite(total) && total >= 0) {
                accountBatchProgressState.total = Math.max(accountBatchProgressState.total, total);
            }
            if (Number.isFinite(completed) && completed >= 0) {
                accountBatchProgressState.completed = Math.max(accountBatchProgressState.completed, completed);
            } else if (data.type === 'account_result') {
                accountBatchProgressState.completed = Math.max(
                    accountBatchProgressState.completed,
                    accountBatchProgressState.success + accountBatchProgressState.failed,
                );
            }
            for (const [key, sourceKey] of [
                ['success', 'success_count'],
                ['failed', 'failed_count'],
                ['skipped', 'skipped_count'],
                ['networkErrors', 'network_error_count'],
                ['recheckTotal', 'recheck_total'],
                ['recheckCompleted', 'recheck_completed'],
            ]) {
                const value = Number(data[sourceKey]);
                if (Number.isFinite(value) && value >= 0) {
                    accountBatchProgressState[key] = value;
                }
            }
            if (typeof data.phase === 'string') {
                accountBatchProgressState.phase = data.phase;
            }
            if (data.email) {
                accountBatchProgressState.currentEmail = String(data.email);
            }
            renderAccountBatchProgress();
        }

        function finishAccountBatchProgress(status = 'completed', data = {}) {
            updateAccountBatchProgress(data);
            accountBatchProgressState.active = false;
            accountBatchProgressState.stopRequested = false;
            accountBatchProgressState.status = status;
            if (status === 'completed' && accountBatchProgressState.total > 0) {
                accountBatchProgressState.completed = accountBatchProgressState.total;
            }
            renderAccountBatchProgress();
        }

        function clearAccountBatchProgress() {
            if (accountBatchProgressState.source) {
                accountBatchProgressState.source.close();
            }
            Object.assign(accountBatchProgressState, {
                active: false,
                kind: '',
                label: '',
                status: 'idle',
                total: 0,
                completed: 0,
                success: 0,
                failed: 0,
                skipped: 0,
                networkErrors: 0,
                phase: '',
                recheckTotal: 0,
                recheckCompleted: 0,
                currentEmail: '',
                stopUrl: '',
                stopRequested: false,
                source: null,
            });
            renderAccountBatchProgress();
        }

        function isAccountBatchProgressActive() {
            return accountBatchProgressState.active;
        }

        async function runSelectedAccountRefreshProgress(streamUrl) {
            if (typeof startRefreshRuntimeLogSession === 'function') {
                startRefreshRuntimeLogSession(
                    '正在准备批量刷新任务',
                    '已提交批量刷新任务',
                    '批量刷新已建立进度连接',
                );
            }
            return new Promise((resolve, reject) => {
                const source = new EventSource(streamUrl);
                accountBatchProgressState.source = source;
                let settled = false;

                const settle = (result, error = null) => {
                    if (settled) {
                        return;
                    }
                    settled = true;
                    source.close();
                    if (accountBatchProgressState.source === source) {
                        accountBatchProgressState.source = null;
                    }
                    if (error) {
                        reject(error);
                    } else {
                        resolve(result);
                    }
                };

                source.onmessage = event => {
                    let data;
                    try {
                        data = JSON.parse(event.data);
                    } catch (error) {
                        if (typeof appendRefreshRuntimeLog === 'function') {
                            appendRefreshRuntimeLog('error', '日志解析失败', error.message || '收到无法解析的刷新事件');
                        }
                        settle(null, error);
                        return;
                    }

                    if (data.type === 'start') {
                        if (typeof appendRefreshRuntimeLog === 'function') {
                            appendRefreshRuntimeLog('info', '任务开始', `本次共需处理 ${data.total || 0} 个账号`);
                            updateRefreshLogSummary(`任务运行中：0 / ${data.total || 0}`);
                        }
                        updateAccountBatchProgress(data);
                        return;
                    }
                    if (data.type === 'progress') {
                        if (typeof appendRefreshRuntimeLog === 'function') {
                            appendRefreshRuntimeLog(
                                'info',
                                `开始刷新 ${data.email || '-'}`,
                                `进度 ${data.current || 0}/${data.total || 0}`,
                            );
                            updateRefreshLogSummary(`任务运行中：${Math.max(0, Number(data.current || 0) - 1)} / ${data.total || 0}`);
                        }
                        updateAccountBatchProgress(data);
                        return;
                    }
                    if (data.type === 'account_result') {
                        if (typeof appendRefreshRuntimeLog === 'function') {
                            appendRefreshRuntimeLog(
                                data.status === 'failed' ? 'error' : 'success',
                                `${data.email || '-'} ${data.status === 'failed' ? '刷新失败' : '刷新成功'}`,
                                data.error_message || `累计成功 ${data.success_count || 0}，失败 ${data.failed_count || 0}`,
                            );
                            updateRefreshLogSummary(`任务运行中：${data.processed_count || 0} / ${data.total || 0}`);
                        }
                        updateAccountBatchProgress(data);
                        return;
                    }
                    if (data.type === 'delay') {
                        if (typeof appendRefreshRuntimeLog === 'function') {
                            appendRefreshRuntimeLog(
                                'warn',
                                '等待下一批',
                                `等待 ${Number(data.seconds || 0)} 秒后继续`,
                            );
                            updateRefreshLogSummary(`任务运行中：${accountBatchProgressState.completed} / ${accountBatchProgressState.total}，等待 ${Number(data.seconds || 0)} 秒`);
                        }
                        updateAccountBatchProgress({
                            ...data,
                            email: `等待 ${Number(data.seconds || 0)} 秒后继续`,
                        });
                        return;
                    }
                    if (data.type === 'complete') {
                        if (typeof appendRefreshRuntimeLog === 'function') {
                            appendRefreshRuntimeLog(
                                Number(data.failed_count || 0) > 0 ? 'warn' : 'success',
                                '任务完成',
                                `成功 ${data.success_count || 0}，失败 ${data.failed_count || 0}`,
                            );
                            updateRefreshLogSummary(`任务已完成：${Number(data.success_count || 0) + Number(data.failed_count || 0)} / ${data.total || 0}`);
                        }
                        finishAccountBatchProgress('completed', data);
                        settle(data);
                        return;
                    }
                    if (data.type === 'stopped') {
                        if (typeof appendRefreshRuntimeLog === 'function') {
                            appendRefreshRuntimeLog('warn', '任务已停止', data.message || '批量刷新任务已停止');
                            updateRefreshLogSummary(`任务已停止：已处理 ${data.processed_count || 0} / ${data.total || 0}`);
                        }
                        finishAccountBatchProgress('stopped', data);
                        settle(data);
                        return;
                    }
                    if (data.type === 'conflict' || data.type === 'error') {
                        if (typeof appendRefreshRuntimeLog === 'function') {
                            appendRefreshRuntimeLog('error', '任务执行失败', data.message || '批量刷新任务执行失败');
                            updateRefreshLogSummary('任务执行失败');
                        }
                        finishAccountBatchProgress('error', data);
                        settle(data);
                    }
                };
                source.onerror = () => {
                    const error = new Error('批量刷新进度连接中断');
                    if (typeof appendRefreshRuntimeLog === 'function') {
                        appendRefreshRuntimeLog('error', '连接中断', error.message);
                        updateRefreshLogSummary('连接已中断');
                    }
                    settle(null, error);
                };
            });
        }

        function toggleAccountFilterMenu(event) {
            event?.stopPropagation();
            const menu = document.getElementById('accountFilterMenu');
            const toggle = document.getElementById('accountFilterToggleBtn');
            if (!menu) return;

            const willOpen = !menu.classList.contains('open');
            if (willOpen) {
                closeAccountBatchMenu();
            } else if (typeof closeTagFilterDropdown === 'function') {
                closeTagFilterDropdown();
            }
            menu.classList.toggle('open', willOpen);
            toggle?.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
        }

        function closeAccountFilterMenu() {
            const menu = document.getElementById('accountFilterMenu');
            const toggle = document.getElementById('accountFilterToggleBtn');
            menu?.classList.remove('open');
            toggle?.setAttribute('aria-expanded', 'false');
            if (typeof closeTagFilterDropdown === 'function') {
                closeTagFilterDropdown();
            }
        }

        function toggleAccountBatchMenu(event) {
            event?.stopPropagation();
            const menu = document.getElementById('accountBatchMenu');
            const toggle = document.getElementById('accountBatchToggleBtn');
            if (!menu) return;

            const willOpen = !menu.classList.contains('open');
            if (willOpen) {
                closeAccountFilterMenu();
            }
            menu.classList.toggle('open', willOpen);
            toggle?.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
            updateBatchActionBar();
        }

        function closeAccountBatchMenu() {
            const menu = document.getElementById('accountBatchMenu');
            const toggle = document.getElementById('accountBatchToggleBtn');
            const bar = document.getElementById('batchActionBar');
            menu?.classList.remove('open');
            toggle?.setAttribute('aria-expanded', 'false');
            if (bar) {
                bar.style.display = 'none';
            }
        }

        function handleGlobalAccountFilterClick(event) {
            if (!event.target.closest('#accountFilterMenu')) {
                closeAccountFilterMenu();
            }
            if (!event.target.closest('#accountBatchMenu')) {
                closeAccountBatchMenu();
            }
        }

        function setAccountBatchButtonLabel(button, label) {
            if (!button) {
                return;
            }
            const labelElement = button.querySelector('[data-batch-label]');
            if (labelElement) {
                labelElement.textContent = label;
                return;
            }
            button.textContent = label;
        }

        function getAccountSelectionCheckboxes() {
            return Array.from(document.querySelectorAll('#accountList .account-select-checkbox'));
        }

        function getAccountSelectionCheckboxById(accountId) {
            return getAccountSelectionCheckboxes()
                .find(checkbox => String(checkbox.value) === String(accountId));
        }

        function setAccountSelectionMode(enabled) {
            accountSelectionMode = !!enabled;
            document.getElementById('accountPanel')?.classList.toggle('account-selection-mode', accountSelectionMode);
            document.querySelectorAll('.account-selection-mode-btn').forEach(button => {
                button.classList.toggle('active', accountSelectionMode);
                button.setAttribute('aria-pressed', accountSelectionMode ? 'true' : 'false');
                button.title = accountSelectionMode ? '退出批量选择' : '批量选择';
            });
            if (!accountSelectionMode) {
                accountSelectionDragState = null;
            }
        }

        function toggleAccountSelectionMode() {
            setAccountSelectionMode(!accountSelectionMode);
        }

        function setAccountSelectionAnchor(checkbox) {
            if (checkbox) {
                accountSelectionAnchorId = String(checkbox.value);
            }
        }

        function setAccountSelectionRange(fromCheckbox, toCheckbox, checked) {
            const checkboxes = getAccountSelectionCheckboxes();
            const fromIndex = checkboxes.indexOf(fromCheckbox);
            const toIndex = checkboxes.indexOf(toCheckbox);
            if (fromIndex === -1 || toIndex === -1) {
                return false;
            }

            const start = Math.min(fromIndex, toIndex);
            const end = Math.max(fromIndex, toIndex);
            for (let index = start; index <= end; index += 1) {
                checkboxes[index].checked = checked;
            }
            return true;
        }

        function applyAccountSelectionFromCheckbox(checkbox, event = null) {
            if (!checkbox) {
                return;
            }

            if (event?.shiftKey && accountSelectionAnchorId) {
                const anchor = getAccountSelectionCheckboxById(accountSelectionAnchorId);
                if (anchor && setAccountSelectionRange(anchor, checkbox, checkbox.checked)) {
                    event.preventDefault?.();
                }
            }
            setAccountSelectionAnchor(checkbox);
            updateBatchActionBar();
        }

        function handleAccountSelectionCheckboxClick(event) {
            event.stopPropagation();
            if (accountSelectionMode && Date.now() < accountSelectionSuppressClickUntil) {
                event.preventDefault();
                return;
            }
            applyAccountSelectionFromCheckbox(event.currentTarget, event);
        }

        function handleAccountRowSelectionClick(event) {
            if (Date.now() < accountSelectionSuppressClickUntil) {
                event?.preventDefault?.();
                return;
            }
            if (event?.target?.closest?.('.account-menu-wrap, .account-action-btn, .account-menu-trigger, .account-menu-panel, .account-error-btn, button, input, a')) {
                return;
            }

            const item = event.currentTarget;
            const checkbox = item?.querySelector?.('.account-select-checkbox');
            if (!checkbox) {
                return;
            }

            event?.preventDefault?.();
            if (event?.shiftKey && accountSelectionAnchorId) {
                checkbox.checked = true;
                applyAccountSelectionFromCheckbox(checkbox, event);
            } else {
                checkbox.checked = !checkbox.checked;
                applyAccountSelectionFromCheckbox(checkbox, event);
            }
        }

        function setAccountDragSelection(checkbox) {
            if (!accountSelectionDragState || !checkbox) {
                return;
            }
            const accountId = String(checkbox.value);
            if (accountSelectionDragState.visitedIds.has(accountId)) {
                return;
            }
            accountSelectionDragState.visitedIds.add(accountId);
            checkbox.checked = accountSelectionDragState.targetChecked;
            setAccountSelectionAnchor(checkbox);
            updateBatchActionBar();
        }

        function handleAccountSelectionPointerDown(event) {
            if (!accountSelectionMode || event.button !== 0) {
                return;
            }
            const startedOnCheckbox = !!event.target.closest('.account-select-checkbox');
            if (!startedOnCheckbox && event.target.closest('.account-menu-wrap, .account-action-btn, .account-menu-trigger, .account-menu-panel, .account-error-btn, button, input, a')) {
                return;
            }

            const item = event.target.closest('.account-item');
            const checkbox = item?.querySelector?.('.account-select-checkbox');
            if (!checkbox) {
                return;
            }

            event.preventDefault();
            accountSelectionSuppressClickUntil = Date.now() + 350;
            accountSelectionDragState = {
                pointerId: event.pointerId,
                targetChecked: !checkbox.checked,
                visitedIds: new Set()
            };
            document.getElementById('accountList')?.setPointerCapture?.(event.pointerId);
            setAccountDragSelection(checkbox);
        }

        function handleAccountSelectionPointerMove(event) {
            if (!accountSelectionDragState || event.pointerId !== accountSelectionDragState.pointerId) {
                return;
            }
            event.preventDefault();
            const element = document.elementFromPoint(event.clientX, event.clientY);
            const item = element?.closest?.('#accountList .account-item');
            const checkbox = item?.querySelector?.('.account-select-checkbox');
            setAccountDragSelection(checkbox);
        }

        function handleAccountSelectionPointerEnd(event) {
            if (!accountSelectionDragState || event.pointerId !== accountSelectionDragState.pointerId) {
                return;
            }
            document.getElementById('accountList')?.releasePointerCapture?.(event.pointerId);
            accountSelectionDragState = null;
        }

        function initAccountSelectionGestures() {
            const accountList = document.getElementById('accountList');
            if (!accountList || accountList.dataset.boundSelectionGestures) {
                return;
            }
            accountList.dataset.boundSelectionGestures = 'true';
            accountList.addEventListener('pointerdown', handleAccountSelectionPointerDown);
            accountList.addEventListener('pointermove', handleAccountSelectionPointerMove);
            accountList.addEventListener('pointerup', handleAccountSelectionPointerEnd);
            accountList.addEventListener('pointercancel', handleAccountSelectionPointerEnd);
            accountList.addEventListener('scroll', positionAccountBatchActionBar, { passive: true });
            window.addEventListener('resize', positionAccountBatchActionBar);
        }

        function resetAccountBatchActionBarPosition() {
            const bar = document.getElementById('batchActionBar');
            if (!bar) return;
            bar.style.removeProperty('--batch-action-top');
            bar.style.removeProperty('--batch-action-max-width');
        }

        function positionAccountBatchActionBar() {
            const bar = document.getElementById('batchActionBar');
            const panel = document.getElementById('accountPanel');
            const firstChecked = document.querySelector('#accountList .account-select-checkbox:checked');
            const firstSelectedItem = firstChecked?.closest('.account-item');

            if (!bar || !panel || !firstSelectedItem || !window.matchMedia('(min-width: 769px)').matches) {
                resetAccountBatchActionBarPosition();
                return;
            }

            const panelRect = panel.getBoundingClientRect();
            const itemRect = firstSelectedItem.getBoundingClientRect();
            const availableWidth = Math.max(260, window.innerWidth - panelRect.right - 16);
            bar.style.setProperty('--batch-action-max-width', `${Math.min(560, Math.round(availableWidth))}px`);

            const barHeight = bar.offsetHeight || 0;
            const minTop = 8;
            const maxTop = Math.max(minTop, panelRect.height - barHeight - 12);
            const selectedTop = itemRect.top - panelRect.top;
            const top = Math.min(Math.max(selectedTop, minTop), maxTop);

            bar.style.setProperty('--batch-action-top', `${Math.round(top)}px`);
        }

        function handleMasterSelectCheckboxChange(checkbox) {
            if (!checkbox) return;
            const allCheckboxes = getAccountSelectionCheckboxes();
            if (!allCheckboxes.length) {
                checkbox.checked = false;
                checkbox.indeterminate = false;
                return;
            }
            const shouldSelectAll = !!checkbox.checked;
            allCheckboxes.forEach(item => {
                item.checked = shouldSelectAll;
            });
            if (!shouldSelectAll) {
                closeAccountBatchMenu();
            }
            updateBatchActionBar();
        }

        async function batchPinSelectedAccounts(pinned) {
            const context = getCurrentAccountBatchSelectionContext();
            const accountIds = getAccountBatchSelectedIds(context);
            if (!accountIds.length) {
                showToast('请先选择邮箱账号', 'warning');
                return;
            }
            closeAccountBatchMenu();
            try {
                const response = await fetch('/api/accounts/batch-pin', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ account_ids: accountIds, pinned: !!pinned })
                });
                const data = await response.json();
                if (!response.ok || !data.success) {
                    handleApiError(data, pinned ? '批量置顶失败' : '批量取消置顶失败');
                    return;
                }
                showToast(
                    pinned
                        ? `已置顶 ${data.updated_count || accountIds.length} 个邮箱`
                        : `已取消置顶 ${data.updated_count || accountIds.length} 个邮箱`,
                    'success'
                );
                if (typeof invalidateAccountCaches === 'function') {
                    invalidateAccountCaches();
                }
                if (typeof refreshVisibleAccountList === 'function') {
                    refreshVisibleAccountList(true);
                }
            } catch (error) {
                showToast(pinned ? '批量置顶失败，请重试' : '批量取消置顶失败，请重试', 'error');
            }
        }

        // 更新批量操作栏状态
        function updateBatchActionBar() {
            const checked = Array.from(document.querySelectorAll('.account-select-checkbox:checked'));
            const allCheckboxes = document.querySelectorAll('#accountList .account-select-checkbox');
            const bar = document.getElementById('batchActionBar');
            const toolbar = document.getElementById('accountToolbar');
            const defaultRow = document.getElementById('accountToolbarDefaultRow');
            const selectionRow = document.getElementById('accountToolbarSelectionRow');
            const masterCheckbox = document.getElementById('accountMasterSelectCheckbox');
            const selectionMasterCheckbox = document.getElementById('accountSelectionMasterCheckbox');
            const selectionPill = document.getElementById('accountSelectionPill');
            const ctxVerifyBtn = document.getElementById('accountCtxVerifyBtn');
            const ctxRefreshBtn = document.getElementById('accountCtxRefreshBtn');
            const batchMenu = document.getElementById('accountBatchMenu');
            const filterSelectionCount = document.getElementById('accountFilterSelectionCount');
            const filterEmptyState = document.getElementById('accountFilterEmptyState');
            const filterSelectedSummary = document.getElementById('accountFilterSelectedSummary');
            const batchSelectedSummary = document.getElementById('accountBatchSelectedSummary');
            const countSpan = document.getElementById('selectedCount');
            const selectAllBtn = document.getElementById('accountSelectAllBtn');
            const batchRefreshBtn = document.getElementById('batchRefreshTokensBtn');
            const batchVerifyBtn = document.getElementById('batchVerifyAccountsBtn');
            const batchOutlookAutoAuthBtn = document.getElementById('batchOutlookAutoAuthBtn');
            const batchCopyBtn = document.getElementById('batchCopyEmailsBtn');
            const batchExportBtn = document.getElementById('batchExportAccountsBtn');
            const batchEnableForwardingBtn = document.getElementById('batchEnableForwardingBtn');
            const batchDisableForwardingBtn = document.getElementById('batchDisableForwardingBtn');
            const batchProxyBtn = document.getElementById('batchProxyBtn');
            const batchPinBtn = document.getElementById('batchPinAccountsBtn');
            const batchUnpinBtn = document.getElementById('batchUnpinAccountsBtn');
            const batchAddTagBtn = document.getElementById('batchAddTagBtn');
            const batchRemoveTagBtn = document.getElementById('batchRemoveTagBtn');
            const batchMoveGroupBtn = document.getElementById('batchMoveGroupBtn');
            const batchDeleteBtn = document.getElementById('batchDeleteAccountsBtn');
            const panel = document.getElementById('accountPanel');
            const refreshableChecked = checked.filter(cb => cb.dataset.refreshable === 'true');
            const autoAuthChecked = checked.filter(cb => (cb.dataset.accountType || 'outlook') === 'outlook');
            const enableForwardingChecked = checked.filter(cb => cb.dataset.forwardEnabled !== 'true');
            const disableForwardingChecked = checked.filter(cb => cb.dataset.forwardEnabled === 'true');
            const isForwardingUpdating = batchEnableForwardingBtn?.dataset.loading === 'true'
                || batchDisableForwardingBtn?.dataset.loading === 'true';
            const isTempContext = !!isTempEmailGroup;
            const loadedAccountCount = allCheckboxes.length;
            const totalAccountCount = Number(accountPaginationState?.total) || loadedAccountCount;
            const isPartialPageLoaded = !isTempContext && totalAccountCount > loadedAccountCount;
            const loadedScopeSuffix = isPartialPageLoaded
                ? `（已加载 ${loadedAccountCount}/${totalAccountCount}）`
                : '';

            const hasSelection = checked.length > 0;
            const allChecked = loadedAccountCount > 0 && checked.length === loadedAccountCount;
            const partiallyChecked = hasSelection && !allChecked;

            [masterCheckbox, selectionMasterCheckbox].forEach(cb => {
                if (!cb) return;
                cb.checked = allChecked;
                cb.indeterminate = partiallyChecked;
                cb.disabled = loadedAccountCount === 0;
            });

            if (toolbar) {
                toolbar.classList.toggle('has-selection', hasSelection);
            }
            if (defaultRow) {
                defaultRow.hidden = hasSelection;
            }
            if (selectionRow) {
                selectionRow.hidden = !hasSelection;
            }
            if (selectionPill) {
                selectionPill.textContent = String(checked.length);
                selectionPill.title = `已选 ${checked.length} 个邮箱`;
            }
            if (ctxVerifyBtn) {
                ctxVerifyBtn.style.display = isTempContext ? 'none' : 'inline-flex';
                ctxVerifyBtn.disabled = !hasSelection || batchVerifyBtn?.dataset.loading === 'true';
            }
            if (ctxRefreshBtn) {
                ctxRefreshBtn.style.display = isTempContext ? 'none' : 'inline-flex';
                ctxRefreshBtn.disabled = refreshableChecked.length === 0 || batchRefreshBtn?.dataset.loading === 'true';
            }

            if (filterSelectionCount) {
                filterSelectionCount.textContent = String(checked.length);
                filterSelectionCount.hidden = true;
            }
            if (filterEmptyState) {
                filterEmptyState.hidden = checked.length > 0;
            }
            if (filterSelectedSummary) {
                filterSelectedSummary.textContent = checked.length > 0
                    ? `已选 ${checked.length} 项`
                    : '未选择邮箱';
            }
            if (batchSelectedSummary) {
                batchSelectedSummary.textContent = checked.length > 0
                    ? `已选 ${checked.length} 项`
                    : '未选择邮箱';
            }

            if (batchRefreshBtn) batchRefreshBtn.style.display = isTempContext ? 'none' : 'inline-flex';
            if (batchVerifyBtn) batchVerifyBtn.style.display = isTempContext ? 'none' : 'inline-flex';
            if (batchOutlookAutoAuthBtn) batchOutlookAutoAuthBtn.style.display = isTempContext ? 'none' : 'inline-flex';
            if (batchExportBtn) batchExportBtn.style.display = isTempContext ? 'none' : 'inline-flex';
            if (batchEnableForwardingBtn) batchEnableForwardingBtn.style.display = isTempContext ? 'none' : 'inline-flex';
            if (batchDisableForwardingBtn) batchDisableForwardingBtn.style.display = isTempContext ? 'none' : 'inline-flex';
            if (batchProxyBtn) batchProxyBtn.style.display = isTempContext ? 'none' : 'inline-flex';
            if (batchMoveGroupBtn) batchMoveGroupBtn.style.display = isTempContext ? 'none' : 'inline-flex';
            if (batchPinBtn) batchPinBtn.style.display = isTempContext ? 'none' : 'inline-flex';
            if (batchUnpinBtn) batchUnpinBtn.style.display = isTempContext ? 'none' : 'inline-flex';
            if (batchAddTagBtn) batchAddTagBtn.style.display = 'inline-flex';
            if (batchRemoveTagBtn) batchRemoveTagBtn.style.display = 'inline-flex';
            if (batchDeleteBtn) batchDeleteBtn.style.display = 'inline-flex';

            document.querySelectorAll('#batchActionBar .batch-action-section').forEach(section => {
                const hasVisibleAction = Array.from(section.querySelectorAll('.batch-btn'))
                    .some(button => !button.hidden && button.style.display !== 'none');
                section.hidden = !hasVisibleAction;
            });

            if (selectAllBtn) {
                const allLoadedChecked = loadedAccountCount > 0 && checked.length === loadedAccountCount;
                const scopeLabel = isPartialPageLoaded ? '已加载' : '';
                selectAllBtn.textContent = allLoadedChecked
                    ? `取消全选${scopeLabel}`
                    : `全选${scopeLabel}`;
            }

            if (checked.length > 0) {
                bar.style.display = batchMenu?.classList.contains('open') ? 'flex' : 'none';
                panel?.classList.remove('batch-toolbar-active');
                countSpan.textContent = isTempContext
                    ? `已选 ${checked.length} 项`
                    : (refreshableChecked.length > 0 && refreshableChecked.length !== checked.length
                    ? `已选 ${checked.length} 项，可刷新 ${refreshableChecked.length} 项${loadedScopeSuffix}`
                    : `已选 ${checked.length} 项${loadedScopeSuffix}`);
                if (batchRefreshBtn) {
                    const isRefreshing = batchRefreshBtn.dataset.loading === 'true';
                    batchRefreshBtn.disabled = refreshableChecked.length === 0 || isRefreshing;
                    batchRefreshBtn.title = refreshableChecked.length === 0
                        ? '所选账号中没有可刷新的 Outlook 账号'
                        : '';
                    if (!isRefreshing) {
                        setAccountBatchButtonLabel(batchRefreshBtn, refreshableChecked.length > 0
                            ? `刷新 Token${refreshableChecked.length !== checked.length ? ` (${refreshableChecked.length})` : ''}`
                            : '刷新 Token');
                    }
                }
                if (batchVerifyBtn) {
                    const isVerifying = batchVerifyBtn.dataset.loading === 'true';
                    batchVerifyBtn.disabled = isVerifying;
                    batchVerifyBtn.title = isVerifying
                        ? '正在验活，请稍候'
                        : `对已选 ${checked.length} 个邮箱执行验活`;
                    if (!isVerifying) {
                        setAccountBatchButtonLabel(batchVerifyBtn, checked.length > 1
                            ? `批量验活 (${checked.length})`
                            : '批量验活');
                    }
                }
                if (batchOutlookAutoAuthBtn) {
                    const isQueueing = batchOutlookAutoAuthBtn.dataset.loading === 'true';
                    batchOutlookAutoAuthBtn.disabled = autoAuthChecked.length === 0 || isQueueing;
                    batchOutlookAutoAuthBtn.title = autoAuthChecked.length === 0
                        ? '所选账号中没有可加入自动授权的 Outlook 账号'
                        : '将所选 Outlook 账号加入自动化授权队列';
                    if (!isQueueing) {
                        batchOutlookAutoAuthBtn.textContent = autoAuthChecked.length > 0
                            ? `加入自动授权${autoAuthChecked.length !== checked.length ? ` (${autoAuthChecked.length})` : ''}`
                            : '加入自动授权';
                    }
                }
                if (batchCopyBtn) {
                    const isCopying = batchCopyBtn.dataset.loading === 'true';
                    batchCopyBtn.disabled = checked.length === 0 || isCopying;
                    if (!isCopying) {
                        batchCopyBtn.textContent = checked.length > 1
                            ? `复制邮箱 (${checked.length})`
                            : '复制邮箱';
                    }
                }
                if (batchExportBtn) {
                    batchExportBtn.disabled = checked.length === 0;
                    batchExportBtn.textContent = checked.length > 1 ? `导出 (${checked.length})` : '导出';
                }
                if (batchProxyBtn) {
                    const isUpdatingProxy = batchProxyBtn.dataset.loading === 'true';
                    batchProxyBtn.disabled = checked.length === 0 || isUpdatingProxy;
                    if (!isUpdatingProxy) {
                        batchProxyBtn.textContent = checked.length > 1 ? `代理 (${checked.length})` : '代理';
                    }
                }
                if (batchEnableForwardingBtn) {
                    batchEnableForwardingBtn.disabled = enableForwardingChecked.length === 0 || isForwardingUpdating;
                    batchEnableForwardingBtn.title = enableForwardingChecked.length === 0
                        ? '所选账号已全部开启转发'
                        : '';
                    if (batchEnableForwardingBtn.dataset.loading !== 'true') {
                        batchEnableForwardingBtn.textContent = enableForwardingChecked.length > 0
                            ? `开启转发${enableForwardingChecked.length !== checked.length ? ` (${enableForwardingChecked.length})` : ''}`
                            : '开启转发';
                    }
                }
                if (batchDisableForwardingBtn) {
                    batchDisableForwardingBtn.disabled = disableForwardingChecked.length === 0 || isForwardingUpdating;
                    batchDisableForwardingBtn.title = disableForwardingChecked.length === 0
                        ? '所选账号已全部取消转发'
                        : '';
                    if (batchDisableForwardingBtn.dataset.loading !== 'true') {
                        batchDisableForwardingBtn.textContent = disableForwardingChecked.length > 0
                            ? `取消转发${disableForwardingChecked.length !== checked.length ? ` (${disableForwardingChecked.length})` : ''}`
                            : '取消转发';
                    }
                }
                if (batchDeleteBtn) {
                    const isDeleting = batchDeleteBtn.dataset.loading === 'true';
                    batchDeleteBtn.disabled = isDeleting;
                    if (!isDeleting) {
                        batchDeleteBtn.textContent = checked.length > 1 ? `删除 (${checked.length})` : '删除';
                    }
                }
                resetAccountBatchActionBarPosition();
            } else {
                bar.style.display = 'none';
                panel?.classList.remove('batch-toolbar-active');
                resetAccountBatchActionBarPosition();
                if (batchRefreshBtn) {
                    batchRefreshBtn.disabled = true;
                    if (batchRefreshBtn.dataset.loading !== 'true') {
                        batchRefreshBtn.dataset.loading = 'false';
                        setAccountBatchButtonLabel(batchRefreshBtn, '刷新 Token');
                    }
                    batchRefreshBtn.title = '选择邮箱后批量刷新 Token';
                }
                if (batchVerifyBtn) {
                    batchVerifyBtn.disabled = true;
                    if (batchVerifyBtn.dataset.loading !== 'true') {
                        batchVerifyBtn.dataset.loading = 'false';
                        setAccountBatchButtonLabel(batchVerifyBtn, '批量验活');
                    }
                    batchVerifyBtn.title = '选择邮箱后批量验活';
                }
                if (batchOutlookAutoAuthBtn) {
                    batchOutlookAutoAuthBtn.disabled = false;
                    batchOutlookAutoAuthBtn.dataset.loading = 'false';
                    batchOutlookAutoAuthBtn.textContent = '加入自动授权';
                    batchOutlookAutoAuthBtn.title = '';
                }
                if (batchCopyBtn) {
                    batchCopyBtn.disabled = false;
                    batchCopyBtn.dataset.loading = 'false';
                    batchCopyBtn.textContent = '复制邮箱';
                    batchCopyBtn.title = '';
                }
                if (batchExportBtn) {
                    batchExportBtn.disabled = false;
                    batchExportBtn.textContent = '导出';
                    batchExportBtn.title = '';
                }
                if (batchProxyBtn) {
                    batchProxyBtn.disabled = false;
                    batchProxyBtn.dataset.loading = 'false';
                    batchProxyBtn.textContent = '代理';
                    batchProxyBtn.title = '';
                }
                if (batchEnableForwardingBtn) {
                    batchEnableForwardingBtn.disabled = false;
                    batchEnableForwardingBtn.dataset.loading = 'false';
                    batchEnableForwardingBtn.textContent = '开启转发';
                    batchEnableForwardingBtn.title = '';
                }
                if (batchDisableForwardingBtn) {
                    batchDisableForwardingBtn.disabled = false;
                    batchDisableForwardingBtn.dataset.loading = 'false';
                    batchDisableForwardingBtn.textContent = '取消转发';
                    batchDisableForwardingBtn.title = '';
                }
                if (batchDeleteBtn) {
                    batchDeleteBtn.disabled = false;
                    batchDeleteBtn.dataset.loading = 'false';
                    batchDeleteBtn.textContent = '删除';
                }
            }
        }

        let activeAccountBatchSelectionContext = null;
        let pendingAccountBatchModalContext = null;
        let batchActionType = ''; // 'add' or 'remove'

        function normalizeAccountBatchId(value) {
            const normalized = parseInt(value, 10);
            return Number.isFinite(normalized) ? normalized : null;
        }

        function getMainAccountBatchSelectionCheckboxes() {
            return Array.from(document.querySelectorAll('#accountList .account-select-checkbox:checked'));
        }

        function buildAccountBatchSelectionFromCheckboxes(checkboxes, sourceAccounts = currentAccountListSource) {
            const accountById = new Map();
            (Array.isArray(sourceAccounts) ? sourceAccounts : []).forEach(account => {
                const accountId = normalizeAccountBatchId(account?.id);
                if (accountId !== null) {
                    accountById.set(accountId, account);
                }
            });

            return checkboxes
                .map(checkbox => {
                    const accountId = normalizeAccountBatchId(checkbox.value);
                    if (accountId === null) {
                        return null;
                    }
                    const sourceAccount = accountById.get(accountId) || {};
                    return {
                        ...sourceAccount,
                        id: accountId,
                        email: sourceAccount.email || checkbox.dataset.accountEmail || '',
                        aliases: Array.isArray(sourceAccount.aliases) ? sourceAccount.aliases : [],
                        account_type: sourceAccount.account_type || checkbox.dataset.accountType || 'outlook',
                        provider: sourceAccount.provider || 'outlook',
                        forward_enabled: typeof sourceAccount.forward_enabled === 'boolean'
                            ? sourceAccount.forward_enabled
                            : checkbox.dataset.forwardEnabled === 'true',
                    };
                })
                .filter(Boolean);
        }

        function getMainAccountBatchSelectionContext() {
            const selectedCheckboxes = getMainAccountBatchSelectionCheckboxes();
            const selectedAccounts = buildAccountBatchSelectionFromCheckboxes(selectedCheckboxes);
            const selectedIds = selectedAccounts.map(account => normalizeAccountBatchId(account.id)).filter(Number.isFinite);
            const context = {
                source: 'main-account-list',
                isTempContext: !!isTempEmailGroup,
                selectedCheckboxes,
                selectedAccounts,
                selectedIds,
                selectedEmails: selectedAccounts.map(account => account.email).filter(Boolean),
                buttons: {
                    copy: document.getElementById('batchCopyEmailsBtn'),
                    export: document.getElementById('batchExportAccountsBtn'),
                    refresh: document.getElementById('batchRefreshTokensBtn'),
                    outlookAutoAuth: document.getElementById('batchOutlookAutoAuthBtn'),
                    enableForwarding: document.getElementById('batchEnableForwardingBtn'),
                    disableForwarding: document.getElementById('batchDisableForwardingBtn'),
                    proxy: document.getElementById('batchProxyBtn'),
                    delete: document.getElementById('batchDeleteAccountsBtn'),
                },
                clearSelection: clearAccountSelection,
                updateControls: updateBatchActionBar,
            };
            context.afterMutation = async function afterMainAccountMutation(options = {}) {
                if (context.isTempContext) {
                    delete accountsCache.temp;
                } else if (typeof invalidateAccountCaches === 'function') {
                    invalidateAccountCaches();
                }
                if (Array.isArray(options.deletedEmails) && options.deletedEmails.length && typeof resetSelectedAccountViewIfDeleted === 'function') {
                    resetSelectedAccountViewIfDeleted(options.deletedEmails);
                }
                if (typeof loadGroups === 'function') {
                    await loadGroups();
                }
                if (options.clearSelection !== false && typeof context.clearSelection === 'function') {
                    context.clearSelection();
                }
                if (typeof refreshVisibleAccountList === 'function') {
                    await refreshVisibleAccountList(true);
                }
            };
            return context;
        }

        function snapshotAccountBatchSelectionContext(context) {
            const safeContext = context || getMainAccountBatchSelectionContext();
            return {
                ...safeContext,
                selectedCheckboxes: Array.isArray(safeContext.selectedCheckboxes) ? [...safeContext.selectedCheckboxes] : [],
                selectedIds: Array.isArray(safeContext.selectedIds)
                    ? safeContext.selectedIds.map(normalizeAccountBatchId).filter(Number.isFinite)
                    : [],
                selectedEmails: Array.isArray(safeContext.selectedEmails) ? [...safeContext.selectedEmails] : [],
                selectedAccounts: Array.isArray(safeContext.selectedAccounts)
                    ? safeContext.selectedAccounts.map(account => ({
                        ...account,
                        aliases: Array.isArray(account.aliases) ? [...account.aliases] : [],
                        tags: Array.isArray(account.tags) ? [...account.tags] : [],
                    }))
                    : [],
                buttons: safeContext.buttons || {},
            };
        }

        function withAccountBatchSelectionContext(context, callback) {
            const previousContext = activeAccountBatchSelectionContext;
            activeAccountBatchSelectionContext = snapshotAccountBatchSelectionContext(context);
            try {
                const result = callback();
                if (result && typeof result.then === 'function') {
                    return result.finally(() => {
                        activeAccountBatchSelectionContext = previousContext;
                    });
                }
                activeAccountBatchSelectionContext = previousContext;
                return result;
            } catch (error) {
                activeAccountBatchSelectionContext = previousContext;
                throw error;
            }
        }

        function getCurrentAccountBatchSelectionContext() {
            return activeAccountBatchSelectionContext || getMainAccountBatchSelectionContext();
        }

        function getAccountBatchSelectedIds(context = getCurrentAccountBatchSelectionContext()) {
            return Array.from(new Set((context.selectedIds || [])
                .map(normalizeAccountBatchId)
                .filter(Number.isFinite)));
        }

        function getAccountBatchSelectedAccounts(context = getCurrentAccountBatchSelectionContext()) {
            return Array.isArray(context.selectedAccounts) ? context.selectedAccounts : [];
        }

        function getAccountBatchSelectedEmails(context = getCurrentAccountBatchSelectionContext()) {
            const emailSet = new Set();
            getAccountBatchSelectedAccounts(context)
                .map(account => String(account.email || '').trim())
                .filter(Boolean)
                .forEach(email => emailSet.add(email));
            (context.selectedEmails || [])
                .map(email => String(email || '').trim())
                .filter(Boolean)
                .forEach(email => emailSet.add(email));
            return Array.from(emailSet);
        }

        function getAccountBatchButton(context, name) {
            return context?.buttons?.[name] || null;
        }

        function updateAccountBatchControls(context = getCurrentAccountBatchSelectionContext()) {
            if (typeof context.updateControls === 'function') {
                context.updateControls();
            }
        }

        async function afterSuccessfulAccountBatchMutation(context, options = {}) {
            if (typeof context.afterMutation === 'function') {
                await context.afterMutation(options);
                return;
            }
            if (typeof invalidateAccountCaches === 'function') {
                invalidateAccountCaches();
            }
            if (typeof loadGroups === 'function') {
                await loadGroups();
            }
            if (options.clearSelection !== false && typeof context.clearSelection === 'function') {
                context.clearSelection();
            }
            if (typeof refreshVisibleAccountList === 'function') {
                await refreshVisibleAccountList(true);
            }
        }

        function setPendingAccountBatchModalContext(context = getCurrentAccountBatchSelectionContext()) {
            pendingAccountBatchModalContext = snapshotAccountBatchSelectionContext(context);
            return pendingAccountBatchModalContext;
        }

        function getPendingAccountBatchModalContext() {
            return pendingAccountBatchModalContext || getCurrentAccountBatchSelectionContext();
        }

        function clearPendingAccountBatchModalContext() {
            pendingAccountBatchModalContext = null;
        }

        function toggleSelectAllAccounts() {
            const checkboxes = Array.from(document.querySelectorAll('#accountList .account-select-checkbox'));
            if (!checkboxes.length) return;

            const shouldClear = checkboxes.every(cb => cb.checked);
            checkboxes.forEach(cb => {
                cb.checked = !shouldClear;
            });
            updateBatchActionBar();
        }

        function clearAccountSelection() {
            document.querySelectorAll('#accountList .account-select-checkbox').forEach(cb => {
                cb.checked = false;
            });
            accountSelectionAnchorId = null;
            updateBatchActionBar();
        }

        function getSelectedAccountIds() {
            return getAccountBatchSelectedIds();
        }

        function getSelectedAccounts() {
            return getAccountBatchSelectedAccounts();
        }

        async function copySelectedAccounts() {
            return copySelectedAccountsInternal(false);
        }

        async function copySelectedAccountsWithAliases() {
            return copySelectedAccountsInternal(true);
        }

        async function copySelectedAccountsInternal(includeAliases) {
            const context = getCurrentAccountBatchSelectionContext();
            const btn = getAccountBatchButton(context, 'copy');
            if (!btn || btn.disabled) return;

            const selectedAccounts = getAccountBatchSelectedAccounts(context);
            if (!selectedAccounts.length) {
                showToast('请先选择要复制的邮箱', 'error');
                return;
            }

            const emailSet = new Set();
            selectedAccounts.forEach(account => {
                const candidates = includeAliases
                    ? [account.email].concat(Array.isArray(account.aliases) ? account.aliases : [])
                    : [account.email];
                candidates
                    .map(value => String(value || '').trim())
                    .filter(Boolean)
                    .forEach(email => emailSet.add(email));
            });

            const emailList = Array.from(emailSet);
            if (!emailList.length) {
                showToast('所选账号没有可复制的邮箱', 'error');
                return;
            }

            btn.disabled = true;
            btn.dataset.loading = 'true';
            btn.textContent = '复制中...';

            try {
                await copyTextToClipboard(emailList.join('\n'), `已复制 ${emailList.length} 个邮箱地址`);
            } finally {
                btn.dataset.loading = 'false';
                updateAccountBatchControls(context);
            }
        }

        function exportSelectedAccounts() {
            const context = getCurrentAccountBatchSelectionContext();
            if (context.isTempContext) {
                showToast('临时邮箱暂不支持选中导出', 'error');
                return;
            }

            const accountIds = getAccountBatchSelectedIds(context);
            if (!accountIds.length) {
                showToast('请先选择要导出的邮箱', 'error');
                return;
            }

            startSelectedAccountExport(accountIds);
        }

        async function refreshSelectedAccounts() {
            const context = getCurrentAccountBatchSelectionContext();
            const btn = getAccountBatchButton(context, 'refresh');
            if (!btn || btn.disabled) return;

            const accountIds = getAccountBatchSelectedIds(context);
            const refreshableCount = getAccountBatchSelectedAccounts(context)
                .filter(account => String(account.account_type || 'outlook').toLowerCase() === 'outlook')
                .length;

            if (!accountIds.length) {
                showToast('请先选择要刷新的邮箱', 'error');
                return;
            }
            if (!refreshableCount) {
                showToast('所选账号中没有可刷新的 Outlook 账号', 'error');
                return;
            }
            if (!(await showConfirmModal(`确定要刷新所选 ${accountIds.length} 个邮箱的 Token 吗？`, { title: '批量刷新 Token', confirmText: '确认刷新', danger: false }))) {
                return;
            }

            btn.disabled = true;
            btn.dataset.loading = 'true';
            setAccountBatchButtonLabel(btn, '刷新中...');

            closeAccountBatchMenu();
            startAccountBatchProgress('refresh', refreshableCount, '刷新 Token');

            try {
                const response = await fetch('/api/accounts/refresh-selected-stream', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ account_ids: accountIds })
                });
                const data = await response.json();

                if (!data.success) {
                    finishAccountBatchProgress('error', data);
                    handleApiError(data, '批量刷新失败');
                    return;
                }
                if (!data.stream_url) {
                    const streamError = { success: false, error: '刷新任务缺少进度地址' };
                    finishAccountBatchProgress('error', streamError);
                    handleApiError(streamError, '批量刷新失败');
                    return;
                }

                const result = await runSelectedAccountRefreshProgress(data.stream_url);
                const successCount = Number(result?.success_count || 0);
                const failedCount = Number(result?.failed_count || 0);
                const skippedCount = Number(result?.skipped_count || 0);
                if (result?.type === 'error' || result?.type === 'conflict') {
                    showToast(result.message || '批量刷新失败', 'error');
                    return;
                }
                if (result?.type === 'stopped') {
                    showToast(
                        `批量刷新已停止：成功 ${successCount}，失败 ${failedCount}`,
                        'warning'
                    );
                    return;
                }

                const toastType = failedCount > 0 || skippedCount > 0 ? 'warning' : 'success';
                showToast(
                    `批量刷新完成：成功 ${successCount}，失败 ${failedCount}，跳过 ${skippedCount}`,
                    toastType
                );

                // 选中刷新只影响当前选择，失败时不要自动打开全量 Token 管理器。
                // 当前列表会在下面刷新，失败账号可通过“查看错误”查看详情。
                await loadRefreshStats();

                if (typeof context.clearSelection === 'function') {
                    context.clearSelection();
                }
                if (typeof refreshVisibleAccountList === 'function') {
                    await refreshVisibleAccountList(true);
                }
            } catch (error) {
                finishAccountBatchProgress('error', {
                    error: error?.message || '批量刷新请求失败',
                });
                showToast('批量刷新请求失败', 'error');
            } finally {
                btn.dataset.loading = 'false';
                updateAccountBatchControls(context);
            }
        }

        async function deleteSelectedAccounts() {
            const context = getCurrentAccountBatchSelectionContext();
            const btn = getAccountBatchButton(context, 'delete');
            if (!btn || btn.disabled) return;

            const accountIds = getAccountBatchSelectedIds(context);
            const accountEmails = getAccountBatchSelectedEmails(context);
            const isTempContext = !!context.isTempContext;

            if (!accountIds.length) {
                showToast(isTempContext ? '请先选择要删除的临时邮箱' : '请先选择要删除的邮箱', 'error');
                return;
            }

            const resourceLabel = isTempContext ? '临时邮箱' : '邮箱';
            if (!(await showConfirmModal(`确定要删除所选 ${accountIds.length} 个${resourceLabel}吗？此操作不可恢复。`, { title: `批量删除${resourceLabel}`, confirmText: '确认删除' }))) {
                return;
            }

            btn.disabled = true;
            btn.dataset.loading = 'true';
            btn.textContent = '删除中...';

            try {
                const response = await fetch(isTempContext ? '/api/temp-emails/batch-delete' : '/api/accounts/batch-delete', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(isTempContext
                        ? { temp_email_ids: accountIds }
                        : { account_ids: accountIds })
                });
                const data = await response.json();

                if (!data.success) {
                    handleApiError(data, '批量删除失败');
                    return;
                }

                const deletedEmails = Array.isArray(isTempContext ? data.deleted_emails : data.deleted_accounts)
                    ? (isTempContext ? data.deleted_emails : data.deleted_accounts).map(item => item.email).filter(Boolean)
                    : accountEmails;

                showToast(data.message || `已删除 ${deletedEmails.length} 个${resourceLabel}`, 'success');
                await afterSuccessfulAccountBatchMutation(context, { deletedEmails });
            } catch (error) {
                showToast('批量删除失败', 'error');
            } finally {
                btn.dataset.loading = 'false';
                updateAccountBatchControls(context);
            }
        }

        // 显示批量打标模态框
        async function showBatchTagModal(type) {
            const context = setPendingAccountBatchModalContext();
            const accountIds = getAccountBatchSelectedIds(context);
            if (!accountIds.length) {
                showToast('请先选择要操作的账号', 'error');
                clearPendingAccountBatchModalContext();
                return;
            }
            batchActionType = type;
            const resourceLabel = context.isTempContext ? '临时邮箱' : '账号';
            document.getElementById('batchTagTitle').textContent = type === 'add'
                ? `批量给${resourceLabel}添加标签`
                : `批量移除${resourceLabel}标签`;
            showModal('batchTagModal');

            // 加载标签选项
            await loadTagsForSelect();
        }

        function hideBatchTagModal() {
            clearPendingAccountBatchModalContext();
            hideModal('batchTagModal');
        }

        // 加载标签到下拉框
        async function loadTagsForSelect() {
            const select = document.getElementById('batchTagSelect');
            select.innerHTML = '<option value="">加载中...</option>';

            try {
                const response = await fetch('/api/tags');
                const data = await response.json();
                if (data.success) {
                    let html = '<option value="">请选择标签...</option>';
                    data.tags.forEach(tag => {
                        html += `<option value="${tag.id}">${escapeHtml(tag.name)}</option>`;
                    });
                    select.innerHTML = html;
                }
            } catch (error) {
                select.innerHTML = '<option value="">加载失败</option>';
            }
        }

        // 确认批量打标
        async function confirmBatchTag() {
            const context = getPendingAccountBatchModalContext();
            const tagId = document.getElementById('batchTagSelect').value;
            if (!tagId) {
                showToast('请选择标签', 'error');
                return;
            }

            const accountIds = getAccountBatchSelectedIds(context);
            if (accountIds.length === 0) return;

            try {
                const isTempContext = !!context.isTempContext;
                const response = await fetch(isTempContext ? '/api/temp-emails/tags' : '/api/accounts/tags', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(isTempContext
                        ? {
                            temp_email_ids: accountIds,
                            tag_id: parseInt(tagId, 10),
                            action: batchActionType
                        }
                        : {
                            account_ids: accountIds,
                            tag_id: parseInt(tagId, 10),
                            action: batchActionType
                        })
                });

                const data = await response.json();
                if (data.success) {
                    showToast(data.message, 'success');
                    hideBatchTagModal();
                    await afterSuccessfulAccountBatchMutation(context);
                } else {
                    showToast(data.error || '操作失败', 'error');
                }
            } catch (error) {
                showToast('请求失败', 'error');
            } finally {
                updateAccountBatchControls(context);
            }
        }

        // ==================== 批量代理设置 ====================

        function showBatchProxyModal() {
            const context = setPendingAccountBatchModalContext();
            if (context.isTempContext) {
                showToast('临时邮箱不支持账号代理设置', 'error');
                clearPendingAccountBatchModalContext();
                return;
            }
            const accountIds = getAccountBatchSelectedIds(context);
            if (!accountIds.length) {
                showToast('请先选择要设置代理的邮箱', 'error');
                clearPendingAccountBatchModalContext();
                return;
            }
            document.getElementById('batchProxyUrl').value = '';
            document.getElementById('batchFallbackProxyUrl1').value = '';
            document.getElementById('batchFallbackProxyUrl2').value = '';
            showModal('batchProxyModal');
        }

        function hideBatchProxyModal() {
            clearPendingAccountBatchModalContext();
            hideModal('batchProxyModal');
        }

        async function confirmBatchProxy() {
            const context = getPendingAccountBatchModalContext();
            const btn = getAccountBatchButton(context, 'proxy');
            const accountIds = getAccountBatchSelectedIds(context);
            if (!accountIds.length) {
                showToast('请先选择要设置代理的邮箱', 'error');
                return;
            }

            const proxyUrl = document.getElementById('batchProxyUrl').value.trim();
            const fallbackProxyUrl1 = document.getElementById('batchFallbackProxyUrl1').value.trim();
            const fallbackProxyUrl2 = document.getElementById('batchFallbackProxyUrl2').value.trim();
            const isClearing = !proxyUrl && !fallbackProxyUrl1 && !fallbackProxyUrl2;
            const confirmMessage = isClearing
                ? `确定要清空所选 ${accountIds.length} 个邮箱的账号代理，并改为继承分组代理吗？`
                : `确定要为所选 ${accountIds.length} 个邮箱设置账号代理吗？`;

            if (!(await showConfirmModal(confirmMessage, { title: '设置账号代理', confirmText: '确认', danger: false }))) {
                return;
            }

            if (btn) {
                btn.disabled = true;
                btn.dataset.loading = 'true';
                btn.textContent = '设置中...';
            }

            try {
                const response = await fetch('/api/accounts/batch-update-proxy', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        account_ids: accountIds,
                        proxy_url: proxyUrl,
                        fallback_proxy_url_1: fallbackProxyUrl1,
                        fallback_proxy_url_2: fallbackProxyUrl2
                    })
                });
                const data = await response.json();
                if (!data.success) {
                    handleApiError(data, '批量设置代理失败');
                    return;
                }

                showToast(data.message || '账号代理已更新', 'success');
                hideBatchProxyModal();
                await afterSuccessfulAccountBatchMutation(context);
            } catch (error) {
                showToast('批量设置代理失败', 'error');
            } finally {
                if (btn) {
                    btn.dataset.loading = 'false';
                }
                updateAccountBatchControls(context);
            }
        }

        // ==================== 批量移动分组 ====================

        // 显示批量移动分组模态框
        async function showBatchMoveGroupModal() {
            const context = setPendingAccountBatchModalContext();
            if (context.isTempContext) {
                showToast('临时邮箱不支持移动分组', 'error');
                clearPendingAccountBatchModalContext();
                return;
            }
            const accountIds = getAccountBatchSelectedIds(context);
            if (!accountIds.length) {
                showToast('请先选择要移动的邮箱', 'error');
                clearPendingAccountBatchModalContext();
                return;
            }
            showModal('batchMoveGroupModal');
            await loadGroupsForBatchMove();
        }

        function hideBatchMoveGroupModal() {
            clearPendingAccountBatchModalContext();
            hideModal('batchMoveGroupModal');
        }

        // 加载分组到下拉框
        async function loadGroupsForBatchMove() {
            const select = document.getElementById('batchMoveGroupSelect');
            select.innerHTML = '<option value="">加载中...</option>';

            try {
                const response = await fetch('/api/groups');
                const data = await response.json();
                if (data.success) {
                    let html = '<option value="">请选择分组...</option>';
                    const batchMoveTree = typeof buildGroupTree === 'function' ? buildGroupTree(data.groups) : [];
                    const optionGroups = typeof flattenGroupTree === 'function'
                        ? flattenGroupTree(batchMoveTree)
                        : data.groups;
                    optionGroups.filter(g => !g.is_system).forEach(group => {
                        const label = typeof getGroupOptionLabel === 'function'
                            ? getGroupOptionLabel(group)
                            : normalizeGroupName(group.name);
                        html += `<option value="${group.id}">${escapeHtml(label)}</option>`;
                    });
                    select.innerHTML = html;
                }
            } catch (error) {
                select.innerHTML = '<option value="">加载失败</option>';
            }
        }

        // 确认批量移动分组
        async function confirmBatchMoveGroup() {
            const context = getPendingAccountBatchModalContext();
            const groupId = document.getElementById('batchMoveGroupSelect').value;
            if (!groupId) {
                showToast('请选择目标分组', 'error');
                return;
            }

            const accountIds = getAccountBatchSelectedIds(context);
            if (accountIds.length === 0) return;

            try {
                const response = await fetch('/api/accounts/batch-update-group', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        account_ids: accountIds,
                        group_id: parseInt(groupId, 10)
                    })
                });

                const data = await response.json();
                if (data.success) {
                    showToast(data.message, 'success');
                    hideBatchMoveGroupModal();
                    await afterSuccessfulAccountBatchMutation(context);
                } else {
                    showToast(data.error || '操作失败', 'error');
                }
            } catch (error) {
                showToast('请求失败', 'error');
            } finally {
                updateAccountBatchControls(context);
            }
        }
