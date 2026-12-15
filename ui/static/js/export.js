"use strict";

async function chooseDesktopExportPath(defaultFilename) {
    var bridge = window.pywebview && window.pywebview.api;
    if (!bridge || typeof bridge.save_file_dialog !== "function") {
        return { isDesktop: false, path: "" };
    }
    var selectedPath = await bridge.save_file_dialog(defaultFilename);
    return { isDesktop: true, path: selectedPath || "" };
}

async function exportResult(overwriteRequested) {
    if (state.exportBusy) return;
    if (!state.sessionId || !state.filePath) {
        toast("当前任务不是可直接导出的上传会话", "error");
        return;
    }
    state.exportBusy = true;
    var project = { sessionId: state.sessionId, filePath: state.filePath, fileName: state.fileName, originalFilePath: state.originalFilePath };
    if (typeof setReviewActionBusy === "function") setReviewActionBusy("export");
    updateActionStates();
    try {
        var bridge = window.pywebview && window.pywebview.api;
        var isDesktop = Boolean(bridge && typeof bridge.save_file_dialog === "function");
        if (typeof flushReviewDraft === "function" && !(await flushReviewDraft())) return;
        var overwriteOriginal = overwriteRequested === true && isDesktop && Boolean(project.originalFilePath);
        var destination = { isDesktop: isDesktop, path: "" };
        if (!overwriteOriginal && isDesktop) {
            destination = await chooseDesktopExportPath(project.fileName || "ManualTransFile.json");
            if (!destination.path) {
                toast("已取消导出");
                return;
            }
        }
        el("btn-export").disabled = true;
        el("btn-review-export").disabled = true;
        var payload = {
            session_id: project.sessionId, file_path: project.filePath, file_type: "json",
            column_mappings: [], output_path: destination.path || null,
            overwrite_original: overwriteOriginal,
        };
        var result;
        try {
            result = await API.post("/export", payload);
        } catch (error) {
            if (!overwriteOriginal || !isDesktop) throw error;
            toast(error.message + "；请选择其他保存位置", "error");
            destination = await chooseDesktopExportPath(project.fileName || "ManualTransFile.json");
            if (!destination.path) {
                toast("已取消导出");
                return;
            }
            payload.overwrite_original = false;
            payload.output_path = destination.path;
            result = await API.post("/export", payload);
            overwriteOriginal = false;
        }
        if (state.filePath === project.filePath) {
            state.hasUnexportedResult = false;
            state.exportReady = true;
        }
        var finalization = result.finalization || {};
        if (finalization.confirmation_required && finalization.cleanup_token) {
            // Retain history and its undo log. Deletion is a separate history action.
            try {
                await API.post("/export/finalize", { cleanup_token: finalization.cleanup_token, cleanup: false });
            } catch (error) {
                toast("导出成功，项目清理状态更新失败，历史记录已保留", "error");
            }
        }
        if (result.overwrote_original) {
            toast("已覆盖源文件：" + result.export_path, "success");
        } else if (destination.isDesktop) {
            toast("已导出到：" + result.export_path, "success");
        } else {
            var link = document.createElement("a");
            link.href = "/api/download?path=" + encodeURIComponent(result.export_path)
                + "&filename=" + encodeURIComponent(result.filename || project.fileName);
            link.download = result.filename || project.fileName;
            document.body.appendChild(link);
            link.click();
            link.remove();
            toast("已导出当前结果，项目已保留", "success");
        }
    } catch (error) {
        toast(error.message, "error");
    } finally {
        state.exportBusy = false;
        if (typeof setReviewActionBusy === "function") setReviewActionBusy();
        updateActionStates();
    }
}

async function refreshExportState() {
    var path = activeFilePath();
    if (!path) {
        state.exportReady = false;
        updateActionStates();
        return;
    }
    try {
        var result = await API.get("/export/status?file_path=" + encodeURIComponent(path));
        if (path !== activeFilePath()) return;
        state.exportReady = Boolean(result.ready);
        state.hasUnexportedResult = Boolean(result.dirty);
        state.originalFilePath = result.original_path || "";
    } catch (error) {
        if (path !== activeFilePath()) return;
        state.exportReady = false;
    }
    updateActionStates();
}
