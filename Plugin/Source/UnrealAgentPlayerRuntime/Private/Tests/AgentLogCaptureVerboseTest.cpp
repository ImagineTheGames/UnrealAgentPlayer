#include "AgentLogCapture.h"
#include "Misc/AutomationTest.h"
#include "Misc/OutputDeviceRedirector.h"
#include "UAPLogCaptureLibrary.h"

#if WITH_DEV_AUTOMATION_TESTS

DEFINE_LOG_CATEGORY_STATIC(LogUAPVerboseChosen, Log, All);
DEFINE_LOG_CATEGORY_STATIC(LogUAPVerboseOther, Log, All);

IMPLEMENT_SIMPLE_AUTOMATION_TEST(FAgentLogCaptureVerboseTest, "UAP.LogCapture.VerboseCategory",
    EAutomationTestFlags::EditorContext | EAutomationTestFlags::EngineFilter)

bool FAgentLogCaptureVerboseTest::RunTest(const FString& Parameters)
{
    FAgentLogCapture Ring(1024);
    GLog->AddOutputDevice(&Ring);

    const auto Held = [&Ring](const TCHAR* Marker)
    {
        GLog->FlushThreadedLogs();
        TArray<FAgentLogEntry> Entries;
        int64 Cursor = 0;
        Ring.ReadSince(0, 1024, NAME_None, EAgentLogVerbosity::VeryVerbose, Entries, Cursor);
        return Entries.ContainsByPredicate([Marker](const FAgentLogEntry& Entry) { return Entry.Message.Contains(Marker); });
    };

    UE_LOG(LogUAPVerboseChosen, Log, TEXT("uap-probe-log"));
    TestTrue(TEXT("precondition: the ring receives Log records"), Held(TEXT("uap-probe-log")));

    // Ring side alone is not enough: UE_LOG drops the line while the category sits at Log.
    FAgentLogCapture::SetVerboseCategory(LogUAPVerboseChosen.GetCategoryName(), true);
    UE_LOG(LogUAPVerboseChosen, Verbose, TEXT("uap-probe-not-raised"));
    TestFalse(TEXT("category at Log never emits Verbose"), Held(TEXT("uap-probe-not-raised")));
    FAgentLogCapture::SetVerboseCategory(LogUAPVerboseChosen.GetCategoryName(), false);

    const FString On = UUAPLogCaptureLibrary::SetVerboseCapture(TEXT("LogUAPVerboseChosen"), true, false);
    TestTrue(FString::Printf(TEXT("enable succeeds: %s"), *On), On.Contains(TEXT("Verbose")));
    UE_LOG(LogUAPVerboseChosen, Verbose, TEXT("uap-probe-chosen"));
    TestTrue(TEXT("chosen category's Verbose line is held"), Held(TEXT("uap-probe-chosen")));

    // Raised by someone else, not chosen: still dropped by the ring.
    LogUAPVerboseOther.SetVerbosity(ELogVerbosity::Verbose);
    UE_LOG(LogUAPVerboseOther, Verbose, TEXT("uap-probe-other"));
    TestFalse(TEXT("unchosen category's Verbose line is dropped"), Held(TEXT("uap-probe-other")));
    LogUAPVerboseOther.SetVerbosity(ELogVerbosity::Log);

    UUAPLogCaptureLibrary::SetVerboseCapture(TEXT("LogUAPVerboseChosen"), false, false);
    TestEqual(TEXT("disable restores the default verbosity"),
        (int32)LogUAPVerboseChosen.GetVerbosity(), (int32)ELogVerbosity::Log);
    UE_LOG(LogUAPVerboseChosen, Verbose, TEXT("uap-probe-off"));
    TestFalse(TEXT("nothing held after disable"), Held(TEXT("uap-probe-off")));

    TestTrue(TEXT("unknown category is refused"),
        UUAPLogCaptureLibrary::SetVerboseCapture(TEXT("LogUAPNoSuchCategory"), true, false).Contains(TEXT("no registered")));
    TestTrue(TEXT("'global' is refused"),
        UUAPLogCaptureLibrary::SetVerboseCapture(TEXT("global"), true, false).Contains(TEXT("no registered")));

    GLog->RemoveOutputDevice(&Ring);
    return true;
}

#endif
