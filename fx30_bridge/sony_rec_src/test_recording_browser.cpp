// SDK-boundary mocks: no Init/Connect calls and no real camera operations.
#define main sony_rec_main_unused
#include "SonyRec.cpp"
#undef main
#include <cassert>
#include <fstream>

static int failure = 0;
static CrInt64u recording = SDK::CrMovie_Recording_State_Not_Recording;
static CrInt64u writing = SDK::CrMediaSlotWritingState_NotWriting;
static Callback* testCallback = nullptr;
static bool completeTransfer = true;
static bool wrongSize = false;
static bool appendExtension = false;

namespace SCRSDK {
extern "C" CrError GetSelectDeviceProperties(CrDeviceHandle, CrInt32u, CrInt32u* codes,
                                              CrDeviceProperty** properties, CrInt32* count) {
    *properties = new CrDeviceProperty[1]; *count = 1;
    (*properties)[0].SetCode(*codes);
    (*properties)[0].SetCurrentValue(*codes == CrDeviceProperty_RecordingState ? recording
        : *codes == CrDeviceProperty_ContentsTransferStatus ? CrContentsTransfer_ON : writing);
    return CrError_None;
}
extern "C" CrError ReleaseDeviceProperties(CrDeviceHandle, CrDeviceProperty* value) {
    delete[] value; return CrError_None;
}
extern "C" CrError GetRemoteTransferContentsInfoList(CrDeviceHandle, CrSlotNumber,
    CrGetContentsInfoListType, CrCaptureDate*, CrInt32u, CrContentsInfo** contents, CrInt32u* count) {
    *contents = nullptr; *count = 0;
    return failure == 1 ? CrError_Generic_NotSupported : CrError_None;
}
extern "C" CrError GetDateFolderList(CrDeviceHandle, CrMtpFolderInfo** folders, CrInt32u* count) {
    *folders = nullptr; *count = 0;
    if (failure == 1) return CrError_Generic_NotSupported;
    *folders = new CrMtpFolderInfo[1]; *count = 1;
    (*folders)[0].handle = 10;
    (*folders)[0].folderName = new char[9];
    std::strcpy((*folders)[0].folderName, "20261119");
    (*folders)[0].folderNameSize = 9;
    return CrError_None;
}
extern "C" CrError ReleaseDateFolderList(CrDeviceHandle, CrMtpFolderInfo* value) {
    delete[] value; return CrError_None;
}
extern "C" CrError GetContentsHandleList(CrDeviceHandle, CrFolderHandle,
                                        CrContentHandle** handles, CrInt32u* count) {
    *handles = nullptr; *count = 0;
    if (failure == 2) return CrError_Generic_NotSupported;
    *handles = new CrContentHandle[2]{21,22}; *count = 2;
    return CrError_None;
}
extern "C" CrError ReleaseContentsHandleList(CrDeviceHandle, CrContentHandle* value) {
    delete[] value; return CrError_None;
}
extern "C" CrError GetContentsDetailInfo(CrDeviceHandle, CrContentHandle handle, CrMtpContentsInfo* content) {
    if (failure == 3 && handle == 22) return CrError_Generic_NotSupported;
    content->handle = handle;
    content->contentSize = 4;
    content->width = handle == 21 ? 3840 : 0;
    content->height = handle == 21 ? 2160 : 0;
    std::strcpy(content->dateChar, "20261119T090536");
    const char* name = handle == 21 ? "C0001.MP4" : "C0001.XML";
    content->fileNameSize = std::strlen(name)+1;
    content->fileName = new char[content->fileNameSize];
    std::strcpy(content->fileName, name);
    return CrError_None;
}
extern "C" CrError PullContentsFile(CrDeviceHandle, CrContentHandle handle, CrPropertyStillImageTransSize,
                                     CrChar* path, CrChar* name) {
    std::ofstream(std::filesystem::path(path)/(std::string(name) + (appendExtension ? ".MP4" : ""))) << (wrongSize ? "x" : "data");
    if (completeTransfer) testCallback->OnNotifyContentsTransfer(CrNotify_ContentsTransfer_Complete, handle, name);
    else testCallback->OnWarning(CrWarning_ContentsTransferMode_StatusError);
    return CrError_None;
}
}

int main() {
    assert(browserIdle(1).ok);
    recording = SDK::CrMovie_Recording_State_Recording;
    assert(!browserIdle(1).ok);
    recording = 99;  // unknown != idle
    assert(!browserIdle(1).ok);
    recording = SDK::CrMovie_Recording_State_Not_Recording;
    writing = SDK::CrMediaSlotWritingState_ContentsWriting;
    assert(!browserIdle(1).ok);
    writing = SDK::CrMediaSlotWritingState_NotWriting;
    auto inventory = browserInventory(1);
    assert(inventory.files.size() == 2);  // XML is not filtered out
    assert(inventory.files[1].name == "C0001.XML");
    assert(inventory.files[0].slot == 0); // don't invent slot metadata
    failure = 1;
    inventory = browserInventory(1);
    assert(inventory.successfulLists == 0 && inventory.errors.size() == 3);
    failure = 2;
    inventory = browserInventory(1);
    assert(inventory.files.empty() && !inventory.errors.empty());
    failure = 3;
    inventory = browserInventory(1);
    assert(inventory.files.size() == 1 && !inventory.errors.empty());
    failure = 0;
    auto f = browserInventory(1).files[0];
    auto second = f;
    second.handle = 999; // unstable handle is not source identity
    assert(browserKey(f) == browserKey(second));
    second.folder = "other";
    assert(browserKey(f) != browserKey(second));
    Args args;
    args.action = "download-selected";
    args.sourceKey = f.key;
    auto root = std::filesystem::temp_directory_path() /
        ("studioos-sdk-browser-" + std::to_string(std::chrono::steady_clock::now().time_since_epoch().count()));
    assert(std::filesystem::create_directory(root));
    args.destination = root.string();
    Callback cb;
    cb.selectedTransfer = true;
    cb.expectedContentHandle = 21;
    cb.OnNotifyContentsTransfer(SDK::CrNotify_ContentsTransfer_Complete, 99, nullptr);
    assert(!cb.contentsTransferFinished); // unrelated callback cannot verify a file
    testCallback = &cb;
    assert(doBrowse(1, cb, args).ok);
    assert(std::filesystem::file_size(root/"payload.part") == 4);
    assert(!doBrowse(1, cb, args).ok); // nonempty destination never reused
    std::filesystem::remove(root/"payload.part");
    appendExtension = true;
    assert(doBrowse(1, cb, args).ok);
    assert(std::filesystem::file_size(root/"payload.part") == 4);
    assert(!std::filesystem::exists(root/"payload.part.MP4"));
    std::filesystem::remove(root/"payload.part");
    appendExtension = false;
    wrongSize = true;
    assert(!doBrowse(1, cb, args).ok);
    std::filesystem::remove(root/"payload.part");
    wrongSize = false; completeTransfer = false;
    assert(!doBrowse(1, cb, args).ok);
    std::filesystem::remove(root/"payload.part");
    args.sourceKey = "changed source";
    assert(!doBrowse(1, cb, args).ok);
    std::filesystem::remove(root);
    std::cout << "SDK browser mocks passed" << std::endl;
}
