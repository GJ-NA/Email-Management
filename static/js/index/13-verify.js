/* global finishAccountBatchProgress, getSelectedAccountIds, handleApiError, refreshVisibleAccountList, setAccountBatchButtonLabel, showConfirmModal, showToast, startAccountBatchProgress, updateAccountBatchProgress */

function setVerifyButtonLabel(button, label) {
    setAccountBatchButtonLabel(button, label);
}

async function verifySelectedAccounts() {
    const accountIds = typeof getSelectedAccountIds === 'function' ? getSelectedAccountIds() : [];
    const button = document.getElementById('batchVerifyAccountsBtn');
    if (!accountIds.length) {
        showToast('请先选择要验活的邮箱', 'error');
        return;
    }

    if (!(await showConfirmModal(
        `确定对所选 ${accountIds.length} 个邮箱执行 OAuth + Graph API 收件验活吗？Graph API 失败时会自动尝试 OAuth-IMAP。`,
        { title: '批量验活', confirmText: '开始验活', danger: false }
    ))) {
        return;
    }

    if (button) {
        button.disabled = true;
        button.dataset.loading = 'true';
        button.setAttribute('aria-busy', 'true');
        setVerifyButtonLabel(button, '验活中...');
    }

    if (typeof closeAccountBatchMenu === 'function') {
        closeAccountBatchMenu();
    }
    startAccountBatchProgress('verify', accountIds.length, '批量验活');

    try {
        const response = await fetch('/api/accounts/verify-selected', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ account_ids: accountIds, probe_imap: true }),
        });
        const created = await response.json();
        if (!created.success) {
            finishAccountBatchProgress('error', created);
            handleApiError(created, '批量验活失败');
            return;
        }
        if (created.stop_url && typeof setAccountBatchStopUrl === 'function') {
            setAccountBatchStopUrl(created.stop_url);
        }

        let finished = false;
        for (let attempt = 0; attempt < 900; attempt += 1) {
            await new Promise(resolve => setTimeout(resolve, 600));
            const statusResponse = await fetch(created.status_url);
            const status = await statusResponse.json();
            if (!status.success) {
                finishAccountBatchProgress('error', status);
                handleApiError(status, '读取验活进度失败');
                return;
            }
            const results = Array.isArray(status.results) ? status.results : [];
            const ok = results.filter(item => [
                'both_ok',
                'graph_ok',
                'imap_ok',
                'oauth_ok',
                'imap_password_ok',
                'pop3_password_ok',
            ].includes(item.verify_status)).length;
            const failed = results.length - ok;
            const networkErrors = Number(status.network_error_count) || results.filter(item => item.error_category === 'network').length;
            updateAccountBatchProgress({
                total: status.total,
                completed: status.completed,
                success_count: ok,
                failed_count: failed,
                network_error_count: networkErrors,
                phase: status.phase || '',
                recheck_total: status.recheck_total || 0,
                recheck_completed: status.recheck_completed || 0,
                email: results.at(-1)?.email || '',
            });
            if (status.status === 'completed' || status.status === 'stopped' || status.status === 'failed') {
                const finalState = status.status === 'completed'
                    ? 'completed'
                    : (status.status === 'stopped' ? 'stopped' : 'error');
                finishAccountBatchProgress(
                    finalState,
                    {
                        total: status.total,
                        completed: status.completed,
                        success_count: ok,
                        failed_count: failed,
                        network_error_count: networkErrors,
                        email: results.at(-1)?.email || '',
                    },
                );
                const permanentFailed = Math.max(0, failed - networkErrors);
                const recovered = Number(status.recheck_recovered_count || 0);
                const recoveredSuffix = recovered > 0 ? `（复核恢复 ${recovered}）` : '';
                const networkSuffix = networkErrors > 0 ? `，网络异常 ${networkErrors}` : '';
                const summaryPrefix = status.status === 'stopped' ? '验活已停止' : '验活完成';
                showToast(`${summaryPrefix}：有效 ${ok}${recoveredSuffix}，失效 ${permanentFailed}${networkSuffix}`, failed || status.status === 'stopped' ? 'warning' : 'success');
                finished = true;
                if (typeof refreshVisibleAccountList === 'function') {
                    await refreshVisibleAccountList(true);
                }
                break;
            }
        }
        if (!finished) {
            finishAccountBatchProgress('stopped', {
                total: accountIds.length,
                completed: 0,
            });
            showToast('验活任务仍在后台运行，可稍后再次查看状态', 'warning');
        }
    } catch (error) {
        finishAccountBatchProgress('error', {
            error: error?.message || '批量验活请求失败',
        });
        showToast(`批量验活请求失败：${error.message}`, 'error');
    } finally {
        if (button) {
            button.dataset.loading = 'false';
            button.disabled = false;
            button.removeAttribute('aria-busy');
            setVerifyButtonLabel(button, '批量验活');
        }
    }
}
