#pragma once

#include "CoreMinimal.h"
#include "Misc/OutputDevice.h"
#include "UAPAgentTypes.h"

struct FAgentLogEntry
{
    int64 Cursor = 0;
    double TimestampSeconds = 0.0;
    FName Category;
    ELogVerbosity::Type Verbosity = ELogVerbosity::Log;
    FString Message;
};

class UNREALAGENTPLAYERRUNTIME_API FAgentLogCapture : public FOutputDevice
{
public:
    // bInCaptureVerbose false (default) drops Verbose/VeryVerbose records at Serialize: no default read
    // returns them and they fill the ring (ClickUp 17tm466fyyp). Read once by the owner, never per call.
    FAgentLogCapture(int32 Capacity, bool bInCaptureVerbose = false);
    virtual ~FAgentLogCapture();

    virtual void Serialize(const TCHAR* V, ELogVerbosity::Type Verbosity, const FName& Category) override;
    virtual bool CanBeUsedOnAnyThread() const override { return true; }

    int64 GetCursor() const;

    // Categories whose Verbose/VeryVerbose records every ring in the process keeps even when
    // bCaptureVerbose is false. Empty by default. Keeping is all this does: the category's own
    // runtime verbosity decides whether such a record is logged at all (UUAPLogCaptureLibrary).
    static void SetVerboseCategory(FName Category, bool bCapture);
    static bool IsVerboseCategory(FName Category);

    void ReadSince(int64 AfterCursor, int32 MaxLines, FName CategoryFilter,
                   EAgentLogVerbosity MinVerbosity,
                   TArray<FAgentLogEntry>& OutEntries, int64& OutCursor) const;

    // Same read, plus the oldest cursor still held (OutFloor, 0 when empty) and the newest assigned
    // (OutHead, 0 when nothing logged). OutCursor is OutHead when the whole ring was scanned, and the
    // last returned record only when MaxLines cut the scan short (so a follow-up read resumes there).
    void ReadSince(int64 AfterCursor, int32 MaxLines, FName CategoryFilter,
                   EAgentLogVerbosity MinVerbosity,
                   TArray<FAgentLogEntry>& OutEntries, int64& OutCursor,
                   int64& OutFloor, int64& OutHead) const;

private:
    mutable FCriticalSection BufferMutex;
    TArray<FAgentLogEntry> Buffer;
    int32 Capacity = 0;
    int32 Head = 0;
    int32 Size = 0;
    int64 NextCursor = 1;
    bool bCaptureVerbose = false;
};
