// Copyright Imagine Games. All Rights Reserved.
//
// ClickUp 17tm467jg1t: `uap click` said clicked / down_handled / up_handled and SButton::OnClicked never fired.
// SButton clicks on the release only when it is hovered AND holds the pointer capture. An earlier click on a spot with
// no button had left the game viewport holding the capture, so Slate did not tell the next button it was hovered.
// Run with -RenderOffScreen (Slate then uses its null platform: no window reaches the desktop).

#include "AgentInput.h"

#include "Dom/JsonObject.h"
#include "Framework/Application/SlateApplication.h"
#include "Framework/Application/SlateUser.h"
#include "Misc/AutomationTest.h"
#include "Rendering/DrawElements.h"
#include "Rendering/RenderingCommon.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"
#include "Styling/CoreStyle.h"
#include "Widgets/Input/SButton.h"
#include "Widgets/Layout/SConstraintCanvas.h"
#include "Widgets/SViewport.h"
#include "Widgets/SWindow.h"

#if WITH_DEV_AUTOMATION_TESTS

namespace UAPClickHoverTest
{
    /** The capture rule of FSceneViewport for a game with a visible cursor: capture on the down, release on the up only
     *  when that event says no mouse button is held any more (SceneViewport.cpp, OnMouseButtonUp). */
    class FCapturingViewport : public ISlateViewport
    {
    public:
        TWeakPtr<SWidget> Widget;
        bool bNeverRelease = false;   // CapturePermanently with a hidden cursor
        int32 Downs = 0;

        virtual FIntPoint GetSize() const override { return FIntPoint(800, 600); }
        virtual FSlateShaderResource* GetViewportRenderTargetTexture() const override { return nullptr; }
        virtual bool RequiresVsync() const override { return false; }
        virtual FReply OnMouseButtonDown(const FGeometry&, const FPointerEvent&) override
        {
            ++Downs;
            return FReply::Handled().CaptureMouse(Widget.Pin().ToSharedRef());
        }
        virtual FReply OnMouseButtonUp(const FGeometry&, const FPointerEvent& Event) override
        {
            FReply Reply = FReply::Handled();
            if (!bNeverRelease && !Event.IsMouseButtonDown(EKeys::LeftMouseButton) && !Event.IsMouseButtonDown(EKeys::RightMouseButton))
            {
                Reply.ReleaseMouseCapture();
            }
            return Reply;
        }
    };

    /** A window with the game viewport and, inside it as in the game, two buttons and a lot of empty page. */
    struct FFixture
    {
        TSharedRef<FCapturingViewport> Game = MakeShared<FCapturingViewport>();
        TSharedPtr<SWindow> Window;
        TSharedPtr<SButton> Buttons[2];
        int32 Clicks[2] = { 0, 0 };

        FFixture()
        {
            TSharedRef<SConstraintCanvas> Page = SNew(SConstraintCanvas);
            for (int32 I = 0; I < 2; ++I)
            {
                Page->AddSlot().Offset(FMargin(100.f + 300.f * I, 100.f, 200.f, 80.f)).Alignment(FVector2D::ZeroVector)
                [
                    SAssignNew(Buttons[I], SButton).OnClicked_Lambda([this, I]() { ++Clicks[I]; return FReply::Handled(); })
                ];
            }
            TSharedRef<SViewport> Viewport = SNew(SViewport)[ Page ];
            Game->Widget = Viewport;
            Viewport->SetViewportInterface(Game);
            Window = SNew(SWindow).ClientSize(FVector2D(800, 600)).ScreenPosition(FVector2D(50, 50))
                .AutoCenter(EAutoCenter::None).CreateTitleBar(false).UseOSWindowBorder(false).ActivationPolicy(EWindowActivationPolicy::Never)
                [ Viewport ];
            FSlateApplication::Get().AddWindow(Window.ToSharedRef());
            FSlateApplication::Get().GetCursorUser()->ReleaseAllCapture();
            Layout();
        }

        ~FFixture()
        {
            FSlateApplication::Get().GetCursorUser()->ReleaseAllCapture();
            FSlateApplication::Get().DestroyWindowImmediately(Window.ToSharedRef());
        }

        /** Prepass and paint, which is what fills the window's hit-test grid. A -NullRHI run draws nothing itself. */
        void Layout()
        {
            for (int32 Pass = 0; Pass < 2; ++Pass)
            {
                Window->SlatePrepass(1.f);
                FSlateWindowElementList Elements(Window);
                Window->PaintWindow(FSlateApplication::Get().GetCurrentTime(), 0.f, Elements, FWidgetStyle(), true);
            }
        }

        TSharedPtr<FJsonObject> Click(const FVector2D& At)
        {
            const FString Reply = FAgentInput::ClickMouseJson(EAgentMouseButton::Left, FString::SanitizeFloat(At.X), FString::SanitizeFloat(At.Y));
            TSharedPtr<FJsonObject> Out;
            FJsonSerializer::Deserialize(TJsonReaderFactory<>::Create(Reply), Out);
            return Out;
        }
        FVector2D CentreOf(int32 I) const { return FVector2D(Buttons[I]->GetCachedGeometry().GetAbsolutePositionAtCoordinates(FVector2f(0.5f, 0.5f))); }
        TSharedPtr<FJsonObject> ClickButton(int32 I) { return Click(CentreOf(I)); }
        void ClickEmptyPage() { Click(CentreOf(0) + FVector2D(0.0, 250.0)); }
        bool ViewportHasCapture() const { return Game->Widget.Pin()->HasMouseCapture(); }
    };

    /** The fixture really is hit-testable: without this a click that reaches nothing would read as the bug. */
    bool Precondition(FAutomationTestBase& Test, FFixture& F)
    {
        const FVector2D At = F.CentreOf(0);
        const FString Hit = FAgentInput::DescribeWidgetsAt(At, FSlateApplication::CursorUserIndex);
        return Test.TestTrue(FString::Printf(TEXT("precondition: a click at the button's centre (%s) reaches the button, got '%s'"), *At.ToString(), *Hit),
            Hit.EndsWith(TEXT("SButton")));
    }
}

IMPLEMENT_SIMPLE_AUTOMATION_TEST(FUAPClickAfterEmptyPageTest, "UnrealAgentPlayer.Click.ButtonAfterEmptyPage",
    EAutomationTestFlags::EditorContext | EAutomationTestFlags::ProductFilter)
bool FUAPClickAfterEmptyPageTest::RunTest(const FString&)
{
    using namespace UAPClickHoverTest;
    FFixture F;
    if (!Precondition(*this, F)) { return false; }

    F.ClickEmptyPage();
    TestEqual(TEXT("precondition: the empty page passes the press to the game viewport"), F.Game->Downs, 1);
    TestFalse(TEXT("the viewport lets go on the release, as it does for a real mouse"), F.ViewportHasCapture());
    F.ClickButton(0);
    TestEqual(TEXT("the button clicks on the first press after a click on empty page"), F.Clicks[0], 1);
    F.ClickButton(0);
    TestEqual(TEXT("and on the second press"), F.Clicks[0], 2);
    F.ClickButton(1);
    TestEqual(TEXT("another button clicks"), F.Clicks[1], 1);
    return true;
}

IMPLEMENT_SIMPLE_AUTOMATION_TEST(FUAPClickUnderCaptureTest, "UnrealAgentPlayer.Click.ButtonWhileViewportHoldsCapture",
    EAutomationTestFlags::EditorContext | EAutomationTestFlags::ProductFilter)
bool FUAPClickUnderCaptureTest::RunTest(const FString&)
{
    using namespace UAPClickHoverTest;
    FFixture F;
    if (!Precondition(*this, F)) { return false; }

    F.Game->bNeverRelease = true;
    F.ClickEmptyPage();
    if (!TestTrue(TEXT("precondition: the viewport holds the capture"), F.ViewportHasCapture())) { return false; }
    const TSharedPtr<FJsonObject> Reply = F.ClickButton(0);
    TestEqual(TEXT("the button clicks although the viewport held the capture"), F.Clicks[0], 1);
    TestTrue(TEXT("the reply says the target was hovered"), Reply.IsValid() && Reply->HasField(TEXT("hovered")) && Reply->GetBoolField(TEXT("hovered")));
    F.ClickButton(0);
    TestEqual(TEXT("and again"), F.Clicks[0], 2);
    return true;
}

#endif // WITH_DEV_AUTOMATION_TESTS
