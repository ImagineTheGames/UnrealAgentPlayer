#include "UAPAudioWatchLibrary.h"

#include "AgentAudioWatch.h"
#include "Dom/JsonObject.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"

namespace
{
    FString UAPAudioWatchJson(const TSharedRef<FJsonObject>& Obj)
    {
        FString Out;
        TSharedRef<TJsonWriter<TCHAR, TCondensedJsonPrintPolicy<TCHAR>>> W =
            TJsonWriterFactory<TCHAR, TCondensedJsonPrintPolicy<TCHAR>>::Create(&Out);
        FJsonSerializer::Serialize(Obj, W);
        return Out;
    }
}

FString UUAPAudioWatchLibrary::AudioCursor()
{
    TSharedRef<FJsonObject> O = MakeShared<FJsonObject>();
    O->SetBoolField(TEXT("ok"), true);
    O->SetNumberField(TEXT("cursor"), (double)FUAPAudioWatch::GetCursor());
    return UAPAudioWatchJson(O);
}

FString UUAPAudioWatchLibrary::AudioStartedSince(int64 AfterCursor, FString NameFilter, int32 MaxEntries)
{
    TArray<FUAPAudioStart> Hits;
    int64 Cursor = 0, Oldest = 0;
    FUAPAudioWatch::ReadSince(AfterCursor, NameFilter, MaxEntries, Hits, Cursor, Oldest);

    TArray<TSharedPtr<FJsonValue>> Sounds;
    for (const FUAPAudioStart& H : Hits)
    {
        TSharedRef<FJsonObject> S = MakeShared<FJsonObject>();
        S->SetNumberField(TEXT("cursor"), (double)H.Cursor);
        S->SetNumberField(TEXT("t"), H.TimeSeconds);
        S->SetStringField(TEXT("sound"), H.Sound);
        S->SetStringField(TEXT("owner"), H.Owner);
        S->SetStringField(TEXT("location"), FString::Printf(TEXT("%.1f,%.1f,%.1f"), H.Location.X, H.Location.Y, H.Location.Z));
        S->SetNumberField(TEXT("volume"), H.Volume);
        S->SetNumberField(TEXT("pitch"), H.Pitch);
        S->SetBoolField(TEXT("ui"), H.bUI);
        S->SetNumberField(TEXT("device"), H.DeviceId);
        Sounds.Add(MakeShared<FJsonValueObject>(S));
    }
    TSharedRef<FJsonObject> O = MakeShared<FJsonObject>();
    O->SetBoolField(TEXT("ok"), true);
    O->SetNumberField(TEXT("cursor"), (double)Cursor);
    O->SetNumberField(TEXT("oldest_cursor"), (double)Oldest);
    // The ring no longer holds the whole window when the caller's cursor predates its oldest entry.
    O->SetBoolField(TEXT("dropped"), AfterCursor > 0 && AfterCursor + 1 < Oldest);
    O->SetNumberField(TEXT("count"), Sounds.Num());
    O->SetArrayField(TEXT("sounds"), Sounds);
    return UAPAudioWatchJson(O);
}
