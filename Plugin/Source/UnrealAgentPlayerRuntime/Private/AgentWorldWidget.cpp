#include "AgentWorldWidget.h"
#include "AgentWorld.h"

#include "Blueprint/UserWidget.h"
#include "Blueprint/WidgetTree.h"
#include "Components/TextBlock.h"
#include "Components/WidgetComponent.h"
#include "Components/WidgetInteractionComponent.h"
#include "Dom/JsonObject.h"
#include "Engine/World.h"
#include "GameFramework/Actor.h"
#include "InputCoreTypes.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"
#include "UObject/UObjectIterator.h"

namespace
{
    // Not the game's own lasers (VRLaserPointerComponent uses 5 and 6): sharing an index would
    // share capture/focus state with a real hand.
    constexpr int32 GUAPWorldWidgetUser = 9;

    struct FWorldTarget
    {
        TWeakObjectPtr<UWidgetComponent> Component;
        FString Text;
        FString WidgetName;
        FVector2D WidgetPoint = FVector2D::ZeroVector;   // render-target units, top-left origin
        FVector WorldPoint = FVector::ZeroVector;
    };

    FString ToJson(const TSharedRef<FJsonObject>& Obj)
    {
        FString Out;
        TSharedRef<TJsonWriter<TCHAR, TCondensedJsonPrintPolicy<TCHAR>>> Writer =
            TJsonWriterFactory<TCHAR, TCondensedJsonPrintPolicy<TCHAR>>::Create(&Out);
        FJsonSerializer::Serialize(Obj, Writer);
        return Out;
    }

    FString Refuse(const FString& Error)
    {
        TSharedRef<FJsonObject> O = MakeShared<FJsonObject>();
        O->SetBoolField(TEXT("ok"), false);
        O->SetBoolField(TEXT("clicked"), false);
        O->SetStringField(TEXT("error"), Error);
        return ToJson(O);
    }

    // Inverse of UWidgetComponent::GetLocalHitLocation for a planar widget.
    FVector WidgetToWorld(const UWidgetComponent* Comp, const FVector2D& WidgetPoint)
    {
        const FVector2D DrawSize = Comp->GetCurrentDrawSize();
        const FVector2D Pivot = Comp->GetPivot();
        const double LocalY = -(WidgetPoint.X - DrawSize.X * Pivot.X);
        const double LocalZ = -(WidgetPoint.Y - DrawSize.Y * Pivot.Y);
        return Comp->GetComponentTransform().TransformPosition(FVector(0.0, LocalY, LocalZ));
    }

    void CollectTargets(UWorld* World, TArray<FWorldTarget>& Out)
    {
        for (TObjectIterator<UWidgetComponent> It; It; ++It)
        {
            UWidgetComponent* Comp = *It;
            if (!Comp || Comp->GetWorld() != World || !Comp->IsVisible()
                || Comp->GetGeometryMode() != EWidgetGeometryMode::Plane
                || Comp->GetWidgetSpace() != EWidgetSpace::World)
            {
                continue;
            }
            UUserWidget* Root = Comp->GetUserWidgetObject();
            if (!Root || !Root->WidgetTree) { continue; }

            TArray<FWorldTarget> Mine;
            Root->WidgetTree->ForEachWidgetAndDescendants([&](UWidget* W)
            {
                if (!W || !W->IsVisible()) { return; }
                const UTextBlock* Text = Cast<UTextBlock>(W);
                const FGeometry& Geo = W->GetCachedGeometry();
                if (Geo.GetLocalSize().X <= 0.f || Geo.GetLocalSize().Y <= 0.f) { return; }
                // Only texts and named widgets are addressable; a named layout panel would
                // drown the list, so non-text widgets are matched by name only when asked.
                FWorldTarget T;
                T.Component = Comp;
                T.Text = Text ? Text->GetText().ToString().TrimStartAndEnd() : FString();
                T.WidgetName = W->GetName();
                T.WidgetPoint = FVector2D(Geo.GetAbsolutePositionAtCoordinates(FVector2f(0.5f, 0.5f)));
                T.WorldPoint = WidgetToWorld(Comp, T.WidgetPoint);
                Mine.Add(T);
            });
            Out.Append(Mine);
        }
        Out.Sort([](const FWorldTarget& A, const FWorldTarget& B)
        {
            const FString NA = A.Component.IsValid() ? A.Component->GetName() : FString();
            const FString NB = B.Component.IsValid() ? B.Component->GetName() : FString();
            if (NA != NB) { return NA < NB; }
            if (A.WidgetPoint.Y != B.WidgetPoint.Y) { return A.WidgetPoint.Y < B.WidgetPoint.Y; }
            return A.WidgetPoint.X < B.WidgetPoint.X;
        });
    }

    TSharedRef<FJsonObject> Describe(const FWorldTarget& T, int32 Index)
    {
        TSharedRef<FJsonObject> O = MakeShared<FJsonObject>();
        O->SetNumberField(TEXT("index"), Index);
        O->SetStringField(TEXT("text"), T.Text);
        O->SetStringField(TEXT("widget"), T.WidgetName);
        O->SetStringField(TEXT("component"), T.Component.IsValid() ? T.Component->GetName() : FString());
        O->SetStringField(TEXT("owner"), (T.Component.IsValid() && T.Component->GetOwner())
                                             ? T.Component->GetOwner()->GetName() : FString());
        O->SetNumberField(TEXT("x"), T.WidgetPoint.X);
        O->SetNumberField(TEXT("y"), T.WidgetPoint.Y);
        return O;
    }

    // One helper per world, kept for the life of the world so repeated clicks share hover state.
    TMap<TWeakObjectPtr<UWorld>, TWeakObjectPtr<UWidgetInteractionComponent>> GHelpers;

    UWidgetInteractionComponent* GetOrMakeHelper(UWorld* World)
    {
        if (TWeakObjectPtr<UWidgetInteractionComponent>* Found = GHelpers.Find(World))
        {
            if (Found->IsValid()) { return Found->Get(); }
        }
        FActorSpawnParameters Params;
        Params.ObjectFlags |= RF_Transient;
        Params.Name = MakeUniqueObjectName(World, AActor::StaticClass(), TEXT("UAPWorldWidgetHelper"));
        Params.SpawnCollisionHandlingOverride = ESpawnActorCollisionHandlingMethod::AlwaysSpawn;
        AActor* Actor = World->SpawnActor<AActor>(AActor::StaticClass(), FTransform::Identity, Params);
        if (!Actor) { return nullptr; }
        UWidgetInteractionComponent* WIC = NewObject<UWidgetInteractionComponent>(Actor, TEXT("UAPWorldWidgetInteraction"));
        // VirtualUserIndex / PointerIndex must be set BEFORE RegisterComponent (the virtual
        // slate user is created from them in InitializeComponent).
        WIC->VirtualUserIndex = GUAPWorldWidgetUser;
        WIC->PointerIndex = GUAPWorldWidgetUser;
        WIC->InteractionSource = EWidgetInteractionSource::Custom;
        WIC->bShowDebug = false;
        Actor->SetRootComponent(WIC);
        WIC->RegisterComponent();
        GHelpers.Add(World, WIC);
        return WIC;
    }
}

FString FAgentWorldWidget::ClickJson(const FString& Label, const FString& IndexStr, const FString& Action)
{
    UWorld* World = FAgentWorld::GetActiveGameWorld();
    if (!World) { return Refuse(TEXT("no game world: start PIE first (uap pie start)")); }

    const FString Act = Action.IsEmpty() ? FString(TEXT("click")) : Action.ToLower();
    if (Act != TEXT("click") && Act != TEXT("hover") && Act != TEXT("list"))
    {
        return Refuse(FString::Printf(TEXT("unknown action '%s' (click | hover | list)"), *Action));
    }

    TArray<FWorldTarget> All;
    CollectTargets(World, All);

    if (Act == TEXT("list"))
    {
        TArray<TSharedPtr<FJsonValue>> Arr;
        for (int32 i = 0; i < All.Num(); ++i)
        {
            if (All[i].Text.IsEmpty()) { continue; }
            Arr.Add(MakeShared<FJsonValueObject>(Describe(All[i], i)));
        }
        TSharedRef<FJsonObject> O = MakeShared<FJsonObject>();
        O->SetBoolField(TEXT("ok"), true);
        O->SetNumberField(TEXT("count"), Arr.Num());
        O->SetArrayField(TEXT("texts"), Arr);
        return ToJson(O);
    }

    const FString Want = Label.TrimStartAndEnd();
    if (Want.IsEmpty()) { return Refuse(TEXT("give a Label (the text on the control), or action list")); }

    // `index` is the position in the full ordered list so `list` output feeds straight in.
    TArray<int32> Matches;
    for (int32 i = 0; i < All.Num(); ++i)
    {
        if (All[i].Text.Equals(Want, ESearchCase::IgnoreCase)
            || (!All[i].WidgetName.IsEmpty() && All[i].WidgetName.Equals(Want, ESearchCase::IgnoreCase)))
        {
            Matches.Add(i);
        }
    }
    if (Matches.Num() == 0)
    {
        return Refuse(FString::Printf(TEXT("no visible world-space widget reads '%s' (%d visible entries; "
                                           "run `uap click-world --list`). Is the menu open on this client?"),
                                      *Want, All.Num()));
    }
    int32 Chosen = Matches[0];
    if (!IndexStr.IsEmpty())
    {
        if (!IndexStr.IsNumeric()) { return Refuse(TEXT("Index must be a whole number")); }
        Chosen = FCString::Atoi(*IndexStr);
        if (!Matches.Contains(Chosen))
        {
            return Refuse(FString::Printf(TEXT("index %d is not one of the matches for '%s'"), Chosen, *Want));
        }
    }
    else if (Matches.Num() > 1)
    {
        TArray<TSharedPtr<FJsonValue>> Arr;
        for (int32 M : Matches) { Arr.Add(MakeShared<FJsonValueObject>(Describe(All[M], M))); }
        TSharedRef<FJsonObject> O = MakeShared<FJsonObject>();
        O->SetBoolField(TEXT("ok"), false);
        O->SetBoolField(TEXT("clicked"), false);
        O->SetArrayField(TEXT("matches"), Arr);
        O->SetStringField(TEXT("error"), FString::Printf(
            TEXT("%d widgets read '%s': pick one with --index (nothing was pressed)"), Matches.Num(), *Want));
        return ToJson(O);
    }

    const FWorldTarget& Target = All[Chosen];
    UWidgetComponent* Comp = Target.Component.Get();
    if (!Comp) { return Refuse(TEXT("the widget component went away")); }

    UWidgetInteractionComponent* WIC = GetOrMakeHelper(World);
    if (!WIC) { return Refuse(TEXT("could not create the helper interaction component")); }

    // Aim: a hit on the widget plane at the control's centre, 50 cm in front of it.
    const FVector Normal = Comp->GetForwardVector();
    FHitResult Hit;
    Hit.bBlockingHit = true;
    Hit.Component = Comp;
    Hit.Location = Hit.ImpactPoint = Target.WorldPoint;
    Hit.Normal = Hit.ImpactNormal = Normal;
    Hit.TraceStart = Target.WorldPoint + Normal * 50.0;
    Hit.TraceEnd = Target.WorldPoint - Normal * 50.0;
    Hit.Distance = 50.f;
    WIC->SetCustomHitResult(Hit);

    // Hover first: the component traces and routes the move in its tick, which we run now (a
    // timer would return before the press and the caller could not see the outcome).
    WIC->TickComponent(0.f, LEVELTICK_All, nullptr);
    const bool bOver = WIC->IsOverInteractableWidget();
    UWidgetComponent* Hovered = WIC->GetHoveredWidgetComponent();

    TSharedRef<FJsonObject> O = MakeShared<FJsonObject>();
    O->SetObjectField(TEXT("target"), Describe(Target, Chosen));
    O->SetStringField(TEXT("route"), TEXT("widget-interaction-component (own helper, virtual user 9)"));
    O->SetBoolField(TEXT("hovered_component"), Hovered != nullptr);
    O->SetStringField(TEXT("hovered_component_name"), Hovered ? Hovered->GetName() : FString());
    O->SetBoolField(TEXT("over_interactable"), bOver);

    if (!Hovered || Hovered != Comp)
    {
        O->SetBoolField(TEXT("ok"), false);
        O->SetBoolField(TEXT("clicked"), false);
        O->SetStringField(TEXT("error"), TEXT("the aimed point hit no widget on that component "
                                              "(hit-test grid empty: the widget has not painted yet, or it is not interactive)"));
        return ToJson(O);
    }
    if (Act == TEXT("hover"))
    {
        O->SetBoolField(TEXT("ok"), true);
        O->SetBoolField(TEXT("clicked"), false);
        return ToJson(O);
    }
    if (!bOver)
    {
        // Slate found a widget but nothing on the path is interactable (a label on a panel).
        // Pressing would do nothing, so say so instead of reporting a click.
        O->SetBoolField(TEXT("ok"), false);
        O->SetBoolField(TEXT("clicked"), false);
        O->SetStringField(TEXT("error"), FString::Printf(
            TEXT("'%s' is under the pointer but not over an interactable widget (disabled, or only a label). Nothing pressed."), *Want));
        return ToJson(O);
    }

    WIC->PressPointerKey(EKeys::LeftMouseButton);
    WIC->ReleasePointerKey(EKeys::LeftMouseButton);
    O->SetBoolField(TEXT("ok"), true);
    O->SetBoolField(TEXT("clicked"), true);
    return ToJson(O);
}
