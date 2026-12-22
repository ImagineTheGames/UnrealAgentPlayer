#include "AgentLogCapture.h"

#include "HAL/PlatformTime.h"
#include "Misc/OutputDeviceRedirector.h"

// Shared by every ring in the process (editor and runtime subsystems), written from the game
// thread and read from whichever thread logs.
static FCriticalSection GAgentLogCaptureVerboseMutex;
static TSet<FName> GAgentLogCaptureVerboseCategories;

void FAgentLogCapture::SetVerboseCategory(FName Category, bool bCapture)
{
    FScopeLock Lock(&GAgentLogCaptureVerboseMutex);
    if (bCapture)
    {
        GAgentLogCaptureVerboseCategories.Add(Category);
    }
    else
    {
        GAgentLogCaptureVerboseCategories.Remove(Category);
    }
}

bool FAgentLogCapture::IsVerboseCategory(FName Category)
{
    FScopeLock Lock(&GAgentLogCaptureVerboseMutex);
    return GAgentLogCaptureVerboseCategories.Contains(Category);
}

FAgentLogCapture::FAgentLogCapture(int32 InCapacity, bool bInCaptureVerbose)
    : Capacity(FMath::Max(256, InCapacity))
    , bCaptureVerbose(bInCaptureVerbose)
{
    Buffer.SetNum(Capacity);
}

FAgentLogCapture::~FAgentLogCapture()
{
    // Whoever owns this device may free it without having run its shutdown (a -game client's hand-made
    // subsystem is destroyed at engine exit, after which nothing calls ShutdownRuntime). The log thread
    // would then call Serialize on a dead object: "Pure virtual function being called". Removing is
    // idempotent and takes the redirector write lock, so no flush is mid-call into this device afterwards.
    if (GLog)
    {
        GLog->RemoveOutputDevice(this);
    }
}

void FAgentLogCapture::Serialize(const TCHAR* V, ELogVerbosity::Type Verbosity, const FName& Category)
{
    // Verbose and VeryVerbose are numerically above Log. bCaptureVerbose is fixed at construction.
    if (!bCaptureVerbose && Verbosity > ELogVerbosity::Log && !IsVerboseCategory(Category))
    {
        return;
    }
    FScopeLock Lock(&BufferMutex);
    FAgentLogEntry& Slot = Buffer[Head];
    Slot.Cursor = NextCursor++;
    Slot.TimestampSeconds = FPlatformTime::Seconds();
    Slot.Category = Category;
    Slot.Verbosity = Verbosity;
    Slot.Message = V;
    Head = (Head + 1) % Capacity;
    if (Size < Capacity) { ++Size; }
}

int64 FAgentLogCapture::GetCursor() const
{
    FScopeLock Lock(&BufferMutex);
    return NextCursor - 1;
}

static bool PassesFilters(const FAgentLogEntry& E, FName CategoryFilter, EAgentLogVerbosity MinVerbosity)
{
    if (!CategoryFilter.IsNone() && E.Category != CategoryFilter) { return false; }
    return static_cast<uint8>(E.Verbosity) <= static_cast<uint8>(MinVerbosity);
}

void FAgentLogCapture::ReadSince(
    int64 AfterCursor, int32 MaxLines, FName CategoryFilter,
    EAgentLogVerbosity MinVerbosity,
    TArray<FAgentLogEntry>& OutEntries, int64& OutCursor) const
{
    int64 Floor = 0;
    int64 HeadCursor = 0;
    ReadSince(AfterCursor, MaxLines, CategoryFilter, MinVerbosity, OutEntries, OutCursor, Floor, HeadCursor);
}

void FAgentLogCapture::ReadSince(
    int64 AfterCursor, int32 MaxLines, FName CategoryFilter,
    EAgentLogVerbosity MinVerbosity,
    TArray<FAgentLogEntry>& OutEntries, int64& OutCursor,
    int64& OutFloor, int64& OutHead) const
{
    FScopeLock Lock(&BufferMutex);
    OutEntries.Reserve(FMath::Min(MaxLines, Size));
    int32 Start = (Head - Size + Capacity) % Capacity;
    int32 Idx = Start;
    OutFloor = Size > 0 ? Buffer[Start].Cursor : 0;
    OutHead = NextCursor - 1;
    bool bQuotaCut = false;
    for (int32 i = 0; i < Size; ++i)
    {
        if (OutEntries.Num() >= MaxLines) { bQuotaCut = true; break; }
        const FAgentLogEntry& E = Buffer[Idx];
        if (E.Cursor > AfterCursor && PassesFilters(E, CategoryFilter, MinVerbosity))
        {
            OutEntries.Add(E);
        }
        Idx = (Idx + 1) % Capacity;
    }
    // Whole ring scanned: nothing past the head is unread, so hand back the head (a filtered read must
    // not leave the cursor behind records it already skipped). Quota cut: resume after the last record.
    OutCursor = (bQuotaCut && OutEntries.Num()) ? OutEntries.Last().Cursor : OutHead;
}
