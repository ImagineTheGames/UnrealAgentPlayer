#include "UAPLogCaptureLibrary.h"

#include "AgentLogCapture.h"
#include "Dom/JsonObject.h"
#include "Misc/OutputDeviceRedirector.h"
#include "Misc/StringOutputDevice.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"

static FString UAPLogCaptureLibraryJson(const TSharedRef<FJsonObject>& Object)
{
    FString Out;
    TSharedRef<TJsonWriter<>> Writer = TJsonWriterFactory<>::Create(&Out);
    FJsonSerializer::Serialize(Object, Writer);
    return Out;
}

// The registered category's exact name and current verbosity, read back through `Log list`
// (the engine has no by-name getter).
static bool UAPLogCaptureLibraryFind(const FString& Wanted, FString& OutName, FString& OutVerbosity)
{
    FStringOutputDevice Listing;
    Listing.SetAutoEmitLineTerminator(true);
    FSelfRegisteringExec::StaticExec(nullptr, *FString::Printf(TEXT("log list %s"), *Wanted), Listing);
    TArray<FString> Lines;
    Listing.ParseIntoArrayLines(Lines);
    for (const FString& Line : Lines)
    {
        TArray<FString> Tokens;
        Line.ParseIntoArrayWS(Tokens);
        if (Tokens.Num() >= 2 && Tokens[0].Equals(Wanted, ESearchCase::IgnoreCase))
        {
            OutName = Tokens[0];
            OutVerbosity = Tokens[1];
            return true;
        }
    }
    return false;
}

FString UUAPLogCaptureLibrary::SetVerboseCapture(const FString& Category, bool bEnable, bool bVeryVerbose)
{
    const TSharedRef<FJsonObject> Body = MakeShared<FJsonObject>();
    FString Name;
    FString Verbosity;
    bool bIdentifier = !Category.IsEmpty();
    for (const TCHAR Char : Category)
    {
        bIdentifier &= FChar::IsAlnum(Char) || Char == TEXT('_');
    }
    // An exact registered name is required, which also keeps "global" and "reset" out of the command.
    if (!bIdentifier || !UAPLogCaptureLibraryFind(Category, Name, Verbosity))
    {
        Body->SetBoolField(TEXT("ok"), false);
        Body->SetStringField(TEXT("error"), FString::Printf(
            TEXT("no registered log category named '%s' (a category in a module that is not loaded yet is not registered)"),
            *Category));
        return UAPLogCaptureLibraryJson(Body);
    }

    const TCHAR* Level = !bEnable ? TEXT("default") : bVeryVerbose ? TEXT("veryverbose") : TEXT("verbose");
    FStringOutputDevice Ignored;
    FSelfRegisteringExec::StaticExec(nullptr, *FString::Printf(TEXT("log %s %s"), *Name, Level), Ignored);
    FAgentLogCapture::SetVerboseCategory(FName(*Name), bEnable);
    UAPLogCaptureLibraryFind(Category, Name, Verbosity);

    Body->SetBoolField(TEXT("ok"), true);
    Body->SetStringField(TEXT("category"), Name);
    Body->SetBoolField(TEXT("capture"), bEnable);
    // What the engine actually applied: a category compiled with a lower ceiling stays below Verbose.
    Body->SetStringField(TEXT("verbosity"), Verbosity);
    return UAPLogCaptureLibraryJson(Body);
}
