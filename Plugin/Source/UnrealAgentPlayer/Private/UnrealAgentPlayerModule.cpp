#include "UnrealAgentPlayerModule.h"
#include "AgentHelperBlueprintDetails.h"
#include "PropertyEditorModule.h"
#include "K2Node_FunctionEntry.h"
#include "Framework/Application/SlateApplication.h"
#include "HAL/FileManager.h"
#include "Misc/FileHelper.h"
#include "Misc/Paths.h"
#include "Widgets/Input/SButton.h"
#include "Widgets/SWindow.h"
#include "Widgets/Text/STextBlock.h"
#if PLATFORM_WINDOWS
#include "Windows/AllowWindowsPlatformTypes.h"
#include <Windows.h>
#include "Windows/HideWindowsPlatformTypes.h"
#endif

DEFINE_LOG_CATEGORY(LogUAP);

#define LOCTEXT_NAMESPACE "FUnrealAgentPlayerModule"

namespace
{
    // Keyboard or mouse used this recently = somebody is at the editor: leave the dialog alone.
    constexpr double UAPPersonIdleSeconds = 60.0;

    // An agent writes the exact title of the modal it wants cancelled into this file.
    FString UAPModalRequestPath()
    {
        return FPaths::ProjectSavedDir() / TEXT("UAP/close-modal.request");
    }

    // Seconds since real keyboard or mouse input on this desktop. uap's in-engine injection does
    // not count. Unknown reads as 0, so it refuses.
    double UAPSecondsSinceHumanInput()
    {
#if PLATFORM_WINDOWS
        LASTINPUTINFO Info = {};
        Info.cbSize = sizeof(Info);
        if (::GetLastInputInfo(&Info))
        {
            // DWORD subtraction survives the tick counter wrapping.
            return static_cast<DWORD>(::GetTickCount() - Info.dwTime) / 1000.0;
        }
#endif
        return 0.0;
    }

    // The only buttons this may ever press. Never OK, Save, Overwrite, Delete, Yes or No.
    bool UAPIsSafeModalLabel(const FString& Label)
    {
        return Label.Equals(TEXT("Cancel"), ESearchCase::CaseSensitive)
            || Label.Equals(TEXT("Skip"), ESearchCase::CaseSensitive)
            || Label.Equals(TEXT("Skip Restore"), ESearchCase::CaseSensitive);    // Restore Packages
    }

    // Untranslated text of every text block under a widget.
    void UAPCollectLabels(SWidget& Widget, TArray<FString>& OutLabels)
    {
        if (Widget.GetType() == FName(TEXT("STextBlock")))
        {
            const FText Text = static_cast<STextBlock&>(Widget).GetText();
            if (const FString* Source = FTextInspector::GetSourceString(Text))
            {
                OutLabels.Add(*Source);
            }
        }
        FChildren* Children = Widget.GetChildren();
        for (int32 Index = 0; Index < Children->Num(); ++Index)
        {
            UAPCollectLabels(Children->GetChildAt(Index).Get(), OutLabels);
        }
    }

    // Visible, enabled buttons whose one label is Cancel or Skip.
    void UAPFindSafeButtons(SWidget& Widget, TArray<SButton*>& OutButtons)
    {
        if (!Widget.GetVisibility().IsVisible() || !Widget.IsEnabled())
        {
            return;
        }
        if (Widget.GetType() == FName(TEXT("SButton")))
        {
            TArray<FString> Labels;
            UAPCollectLabels(Widget, Labels);
            if (Labels.Num() == 1 && UAPIsSafeModalLabel(Labels[0]))
            {
                OutButtons.Add(static_cast<SButton*>(&Widget));
            }
        }
        FChildren* Children = Widget.GetChildren();
        for (int32 Index = 0; Index < Children->Num(); ++Index)
        {
            UAPFindSafeButtons(Children->GetChildAt(Index).Get(), OutButtons);
        }
    }
}

void FUnrealAgentPlayerModule::OnModalLoopTick(float DeltaTime)
{
    const TSharedPtr<SWindow> Modal = FSlateApplication::Get().GetActiveModalWindow();
    if (!Modal.IsValid())
    {
        return;
    }

    const FString Title = Modal->GetTitle().ToString();
    if (LoggedModal.Pin() != Modal)
    {
        LoggedModal = Modal;
        // Only a request written for the dialog that is up counts: drop any older one.
        IFileManager::Get().Delete(*UAPModalRequestPath(), false, false, true);
        UE_LOG(LogUAP, Warning, TEXT("Modal open, editor blocked: title='%s'. To press its Cancel/Skip button, write that title to %s"),
               *Title, *FPaths::ConvertRelativePathToFull(UAPModalRequestPath()));
        GLog->Flush();
        return;
    }

    FString Wanted;
    if (!FFileHelper::LoadFileToString(Wanted, *UAPModalRequestPath()))
    {
        return;
    }
    // A request still being written reads as empty: leave it for the next modal tick.
    Wanted.TrimStartAndEndInline();
    if (Wanted.IsEmpty())
    {
        return;
    }
    IFileManager::Get().Delete(*UAPModalRequestPath());

    const double IdleSeconds = UAPSecondsSinceHumanInput();
    if (!Wanted.Equals(Title, ESearchCase::CaseSensitive))
    {
        UE_LOG(LogUAP, Warning, TEXT("Modal close refused: asked for '%s', open modal is '%s'."), *Wanted, *Title);
    }
    else if (IdleSeconds < UAPPersonIdleSeconds)
    {
        UE_LOG(LogUAP, Warning, TEXT("Modal close refused: somebody is at the editor (keyboard or mouse used %.0f s ago, needs %.0f s idle). Nothing done to '%s'."),
               IdleSeconds, UAPPersonIdleSeconds, *Title);
    }
    else
    {
        TArray<SButton*> Buttons;
        UAPFindSafeButtons(*Modal, Buttons);
        if (Buttons.Num() != 1)
        {
            UE_LOG(LogUAP, Warning, TEXT("Modal close refused: '%s' has %d Cancel/Skip buttons, needs exactly 1. Nothing done."),
                   *Title, Buttons.Num());
        }
        else
        {
            UE_LOG(LogUAP, Warning, TEXT("Pressing Cancel/Skip on modal '%s' on agent request."), *Title);
            Buttons[0]->SimulateClick();
        }
    }
    GLog->Flush();
}

void FUnrealAgentPlayerModule::StartupModule()
{
    UE_LOG(LogUAP, Log, TEXT("UnrealAgentPlayer module started."));
    // PostEngineInit runs before FUnrealEdMisc::OnInit, so this also covers Restore Packages.
    if (FSlateApplication::IsInitialized())
    {
        ModalTickHandle = FSlateApplication::Get().GetOnModalLoopTickEvent().AddRaw(this, &FUnrealAgentPlayerModule::OnModalLoopTick);
    }
    // This module used to set SPI_SETFOREGROUNDLOCKTIMEOUT to 0 - with SPIF_UPDATEINIFILE, so a
    // PERSISTENT per-user Windows setting (HKCU\Control Panel\Desktop\ForegroundLockTimeout) -
    // so that FocusEditorWindow could steal the foreground. FocusEditorWindow is gone (uap never
    // activates a window: owner rule 2026-11-11) and the zero is worse than useless now: it
    // switches OFF the foreground lock that stops a background process, such as this editor
    // opening a PIE window on a remote request, from jumping in front of whatever the human is
    // using. So if an older build left it at 0, put back the Windows default (200000 ms) once.
    // Only the value this plugin itself wrote is touched; any other non-default setting is left.
#if PLATFORM_WINDOWS
    {
        DWORD Timeout = 1;
        if (::SystemParametersInfo(SPI_GETFOREGROUNDLOCKTIMEOUT, 0, &Timeout, 0) && Timeout == 0)
        {
            const BOOL bRestored = ::SystemParametersInfo(SPI_SETFOREGROUNDLOCKTIMEOUT, 0,
                                       (PVOID)(UPTRINT)200000, SPIF_SENDWININICHANGE | SPIF_UPDATEINIFILE);
            UE_LOG(LogUAP, Log, TEXT("Windows foreground-lock timeout was 0 (an older uap build set it persistently); restored the default 200000 ms: %s"),
                   bRestored ? TEXT("ok") : TEXT("FAILED"));
        }
    }
#endif

    FPropertyEditorModule& PropEd = FModuleManager::LoadModuleChecked<FPropertyEditorModule>("PropertyEditor");
    PropEd.RegisterCustomClassLayout(
        UK2Node_FunctionEntry::StaticClass()->GetFName(),
        FOnGetDetailCustomizationInstance::CreateStatic(&FAgentHelperBlueprintDetails::MakeInstance));
}

void FUnrealAgentPlayerModule::ShutdownModule()
{
    if (FSlateApplication::IsInitialized())
    {
        FSlateApplication::Get().GetOnModalLoopTickEvent().Remove(ModalTickHandle);
    }
    if (FModuleManager::Get().IsModuleLoaded("PropertyEditor"))
    {
        FPropertyEditorModule& PropEd = FModuleManager::GetModuleChecked<FPropertyEditorModule>("PropertyEditor");
        PropEd.UnregisterCustomClassLayout(UK2Node_FunctionEntry::StaticClass()->GetFName());
    }
    UE_LOG(LogUAP, Log, TEXT("UnrealAgentPlayer module shutdown."));
}

#undef LOCTEXT_NAMESPACE

IMPLEMENT_MODULE(FUnrealAgentPlayerModule, UnrealAgentPlayer)
