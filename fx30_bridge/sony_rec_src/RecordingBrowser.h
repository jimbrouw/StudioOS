// Included inside SonyRec's anonymous namespace. These operations are separate
// from newest-file recovery and contain no delete, format or record commands.
struct BrowserFile {
    std::string method, key, name, folder, date, utc, type, path;
    CrInt64u size = 0;
    CrInt32u width = 0, height = 0, content = 0, file = 0;
    int slot = 0;
    SDK::CrContentHandle handle = 0;
};

std::string boundedString(const char* data, size_t length) {
    return data ? std::string(data, strnlen(data, length)) : "";
}

std::string browserDate(const SDK::CrCaptureDate& date) {
    if (!date.year) return "";
    std::ostringstream out;
    out << std::setfill('0') << std::setw(4) << date.year << "-"
        << std::setw(2) << date.month << "-" << std::setw(2) << date.day << "T"
        << std::setw(2) << date.hour << ":" << std::setw(2) << date.minute << ":"
        << std::setw(2) << date.sec << "." << std::setw(3) << date.msec;
    return out.str();
}

std::string keyPart(const std::string& value) {
    return std::to_string(value.size()) + ":" + value;
}

std::string browserKey(const BrowserFile& f) {
    // Handles and content IDs are deliberately not source identity: SDK handles
    // may change on reconnect. Ambiguous metadata is rejected rather than guessed.
    return keyPart(f.method) + keyPart(std::to_string(f.slot)) + keyPart(f.folder)
        + keyPart(f.path) + keyPart(f.name) + keyPart(f.date) + keyPart(f.utc)
        + keyPart(std::to_string(f.size));
}

std::string browserFileJson(const BrowserFile& f) {
    std::ostringstream out;
    out << "{\"sourceKey\":\"" << jsonEscape(f.key) << "\",\"method\":\"" << f.method
        << "\",\"fileName\":\"" << jsonEscape(f.name) << "\",\"folder\":\"" << jsonEscape(f.folder)
        << "\",\"sourcePath\":\"" << jsonEscape(f.path) << "\",\"dateLocal\":\"" << jsonEscape(f.date)
        << "\",\"dateUTC\":\"" << jsonEscape(f.utc) << "\",\"type\":\"" << f.type
        << "\",\"sizeBytes\":" << f.size << ",\"width\":" << f.width << ",\"height\":" << f.height
        << ",\"slot\":" << (f.slot ? std::to_string(f.slot) : "null") << "}";
    return out.str();
}

ActionOutcome browserIdle(SDK::CrDeviceHandle handle) {
    ActionOutcome out;
    CrInt64u state = 0;
    if (!readProperty(handle, SDK::CrDeviceProperty_RecordingState, state)
        || state != SDK::CrMovie_Recording_State_Not_Recording) {
        out.error = "Camera is busy or idle state could not be confirmed";
        return out;
    }
    for (auto code : {SDK::CrDeviceProperty_MediaSLOT1_WritingState,
                      SDK::CrDeviceProperty_MediaSLOT2_WritingState}) {
        if (readProperty(handle, code, state) && state != SDK::CrMediaSlotWritingState_NotWriting) {
            out.error = "Camera card is writing or has an unknown writing state";
            return out;
        }
    }
    out.ok = true;
    out.extraJson = "\"idleConfirmed\":true";
    return out;
}

struct BrowserInventory {
    std::vector<BrowserFile> files;
    std::vector<std::string> folders, errors;
    int successfulLists = 0;
};

void browserError(BrowserInventory& inventory, const std::string& operation, CrInt32u code) {
    std::ostringstream out;
    out << operation << " unavailable (SDK 0x" << std::hex << code << ")";
    inventory.errors.push_back(out.str());
}

BrowserInventory browserInventory(SDK::CrDeviceHandle handle) {
    BrowserInventory inventory;
    // Both APIs are queried without extension/resolution filtering. They are
    // distinct views; don't silently discard files based on matching basenames.
    for (auto slot : {SDK::CrSlotNumber_Slot1, SDK::CrSlotNumber_Slot2}) {
        SDK::CrContentsInfo* contents = nullptr;
        CrInt32u count = 0;
        auto status = SDK::GetRemoteTransferContentsInfoList(handle, slot,
            SDK::CrGetContentsInfoListType_All, nullptr, 0, &contents, &count);
        if (CR_FAILED(status) || (count && !contents)) {
            browserError(inventory, "Slot " + std::to_string(slot) + " RemoteTransfer list", status);
        } else {
            ++inventory.successfulLists;
            for (CrInt32u i = 0; i < count; ++i) {
                if (contents[i].filesNum && !contents[i].files) {
                    inventory.errors.push_back("RemoteTransfer content has inaccessible file metadata");
                    continue;
                }
                for (CrInt32u j = 0; j < contents[i].filesNum; ++j) {
                    const auto& file = contents[i].files[j];
                    BrowserFile f;
                    f.method = "remote"; f.slot = static_cast<int>(slot);
                    f.path = boundedString(file.filePath, file.filePathLength);
                    f.name = std::filesystem::path(f.path).filename().string();
                    f.folder = std::filesystem::path(f.path).parent_path().string();
                    f.date = browserDate(contents[i].creationDatetimeLocaltime);
                    f.utc = browserDate(contents[i].creationDatetimeUTC);
                    f.size = file.fileSize; f.content = contents[i].contentId; f.file = file.fileId;
                    f.type = file.fileFormat == SDK::CrContentsFile_FileFormat_Xml ? "Sidecar" : "Other";
                    if (file.isVideoParamExsist) {
                        f.width = file.videoParam.width; f.height = file.videoParam.height;
                        f.type = file.videoParam.proxyStatus ? "Proxy" : "Master";
                    }
                    f.key = browserKey(f);
                    inventory.files.push_back(f);
                }
            }
        }
        if (contents) SDK::ReleaseRemoteTransferContentsInfoList(handle, contents);
    }
    SDK::CrMtpFolderInfo* folders = nullptr;
    CrInt32u folderCount = 0;
    auto status = SDK::GetDateFolderList(handle, &folders, &folderCount);
    if (CR_FAILED(status) || (folderCount && !folders)) {
        browserError(inventory, "Contents Transfer folder list", status);
    } else {
        ++inventory.successfulLists;
        for (CrInt32u i = 0; i < folderCount; ++i) {
            std::string folder = boundedString(folders[i].folderName, folders[i].folderNameSize);
            inventory.folders.push_back(folder);
            SDK::CrContentHandle* handles = nullptr;
            CrInt32u count = 0;
            status = SDK::GetContentsHandleList(handle, folders[i].handle, &handles, &count);
            if (CR_FAILED(status) || (count && !handles)) {
                browserError(inventory, "Contents Transfer folder " + folder, status);
            } else {
                for (CrInt32u j = 0; j < count; ++j) {
                    SDK::CrMtpContentsInfo content;
                    status = SDK::GetContentsDetailInfo(handle, handles[j], &content);
                    if (CR_FAILED(status)) {
                        browserError(inventory, "Contents Transfer file detail", status);
                        continue;
                    }
                    BrowserFile f;
                    f.method = "mtp"; f.handle = handles[j]; f.folder = folder;
                    f.name = boundedString(content.fileName, content.fileNameSize);
                    f.date = boundedString(content.dateChar, sizeof(content.dateChar));
                    f.size = content.contentSize; f.width = content.width; f.height = content.height;
                    f.type = f.width >= 3840 ? "4K video (type unknown)" : "Type unknown";
                    f.key = browserKey(f);
                    inventory.files.push_back(f);
                }
            }
            if (handles) SDK::ReleaseContentsHandleList(handle, handles);
        }
    }
    if (folders) SDK::ReleaseDateFolderList(handle, folders);
    return inventory;
}

ActionOutcome doBrowse(SDK::CrDeviceHandle handle, Callback& cb, const Args& args) {
    ActionOutcome out;
    bool ready = false;
    for (int i = 0; i < 60 && !ready; ++i) {
        CrInt64u state = 0;
        ready = readProperty(handle, SDK::CrDeviceProperty_ContentsTransferStatus, state)
            && state == SDK::CrContentsTransfer_ON;
        if (!ready) std::this_thread::sleep_for(500ms);
    }
    if (!ready) { out.error = "Contents Transfer mode did not become ready"; return out; }
    auto inventory = browserInventory(handle);
    if (!inventory.successfulLists) { out.error = "All SDK inventory methods failed"; return out; }
    if (args.action == "inventory") {
        std::ostringstream data;
        data << "\"completeCardImage\":false,\"files\":[";
        for (size_t i = 0; i < inventory.files.size(); ++i) {
            if (i) data << ",";
            data << browserFileJson(inventory.files[i]);
        }
        data << "],\"folders\":[";
        for (size_t i = 0; i < inventory.folders.size(); ++i) {
            if (i) data << ",";
            data << "\"" << jsonEscape(inventory.folders[i]) << "\"";
        }
        data << "],\"errors\":[";
        for (size_t i = 0; i < inventory.errors.size(); ++i) {
            if (i) data << ",";
            data << "\"" << jsonEscape(inventory.errors[i]) << "\"";
        }
        data << "],\"limitations\":[\"SDK-visible files only; not a complete card image.\","
             << "\"Contents Transfer does not report card slot, full card path, or source checksums.\","
             << "\"The two SDK catalogs can expose the same recording separately; method labels distinguish them.\","
             << "\"Camera timestamps are reported as supplied; timezone is unknown unless UTC is supplied.\"]";
        out.ok = true; out.extraJson = data.str();
        return out;
    }
    const BrowserFile* selected = nullptr;
    for (const auto& file : inventory.files) {
        if (file.key != args.sourceKey) continue;
        if (selected) { out.error = "Source identity is ambiguous; refusing download"; return out; }
        selected = &file;
    }
    if (!selected) { out.error = "Selected source changed or is no longer accessible; refresh the list"; return out; }
    if (args.destination.empty() || !std::filesystem::is_directory(args.destination)) {
        out.error = "A fresh temporary destination directory is required"; return out;
    }
    const auto target = std::filesystem::path(args.destination) / "payload.part";
    // Sony may append the source extension to the requested temporary name.
    const auto extendedTarget = std::filesystem::path(target.string() +
        std::filesystem::path(selected->name).extension().string());
    if (!std::filesystem::is_empty(args.destination) || std::filesystem::exists(target)) {
        out.error = "Temporary transfer directory is not empty"; return out;
    }
    {
        std::lock_guard<std::mutex> lock(cb.mtx);
        cb.selectedTransfer = true; cb.expectedContentHandle = selected->handle;
        cb.contentsTransferFinished = false; cb.contentsTransferOk = false;
        cb.transferFinished = false; cb.transferOk = false; cb.lastError = 0;
    }
    std::string directory = args.destination, filename = "payload.part";
    auto status = selected->method == "mtp"
        ? SDK::PullContentsFile(handle, selected->handle, SDK::CrPropertyStillImageTransSize_Original,
                               directory.data(), filename.data())
        : SDK::GetRemoteTransferContentsDataFile(handle, static_cast<SDK::CrSlotNumber>(selected->slot),
              selected->content, selected->file, 0x5000000, directory.data(), filename.data());
    if (CR_FAILED(status)) { out.error = "SDK rejected selected file transfer"; return out; }
    bool success = false;
    auto lastProgress = std::chrono::steady_clock::now();
    uintmax_t previousSize = 0;
    while (true) {
        std::unique_lock<std::mutex> lock(cb.mtx);
        cb.cv.wait_for(lock, 1s);
        const bool finished = selected->method == "mtp" ? cb.contentsTransferFinished : cb.transferFinished;
        if (finished) {
            success = selected->method == "mtp" ? cb.contentsTransferOk : cb.transferOk;
            break;
        }
        if (cb.disconnected || cb.lastError != 0) break;
        lock.unlock();
        std::error_code ec;
        const auto written = std::filesystem::exists(target) ? target : extendedTarget;
        auto size = std::filesystem::file_size(written, ec);
        if (!ec && size != previousSize) { previousSize = size; lastProgress = std::chrono::steady_clock::now(); }
        if (std::chrono::steady_clock::now() - lastProgress > 180s) break;
    }
    if (!success) {
        if (selected->method == "remote") SDK::ControlGetRemoteTransferContentsDataFile(handle, SDK::CrGetContentsDataControlType_Cancel);
        else SDK::SendCommand(handle, SDK::CrCommandId_CancelContentsTransfer, SDK::CrCommandParam_Down);
        out.error = "Selected transfer failed, disconnected, or made no progress for 180 seconds";
        return out;
    }
    std::error_code ec;
    const auto written = std::filesystem::exists(target) ? target : extendedTarget;
    auto size = std::filesystem::file_size(written, ec);
    if (ec || size != selected->size || std::filesystem::is_symlink(written)) {
        out.error = "SDK completed but local file size did not match inventory"; return out;
    }
    if (written != target) {
        std::filesystem::rename(written, target, ec);
        if (ec) { out.error = "Could not normalize verified temporary filename"; return out; }
    }
    out.ok = true;
    out.extraJson = "\"sourceKey\":\"" + jsonEscape(selected->key) + "\",\"sizeBytes\":" + std::to_string(size);
    return out;
}
