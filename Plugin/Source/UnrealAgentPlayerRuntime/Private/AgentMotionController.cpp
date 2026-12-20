#include "AgentMotionController.h"
#include "Features/IModularFeatures.h"
#include "CoreGlobals.h"
#include "AgentWorld.h"
#include "AgentInput.h"
#include "UnrealAgentPlayerRuntimeModule.h"
#include "Engine/World.h"
#include "Engine/Engine.h"
#include "GameFramework/PlayerController.h"
#include "GameFramework/Pawn.h"
#include "Components/SceneComponent.h"
#include "UObject/UnrealType.h"

static const FName GAgentMCDeviceType = TEXT("UAPAgentController");

// Opt-in [17tm467e9u6]: keep the injected head's X/Y lean on a pawn that does not retain roomscale.
// VRExpansion's OnRep_ReplicatedCameraTransform zeroes the camera's relative X/Y in that case (it
// offsets by the capsule instead), so `xr pose head x y z` moved only Z and a swing/lean read off the
// camera never saw the lean. 1 = after the OnRep call write the FULL pose to the camera's relative
// transform. 0 (default) = unchanged behaviour. Set by `uap xr pose head --keep-lean`.
static TAutoConsoleVariable<int32> CVarUAPXRHeadKeepLean(
    TEXT("uap.XRHeadKeepLean"), 0,
    TEXT("1 = after the OnRep, write the injected head pose's full X/Y/Z to the VR camera's relative "
         "location when the pawn does not retain roomscale (VRE otherwise zeroes X/Y). 0 = off (default)."),
    ECVF_Default);

namespace
{
    // The whole decision, pure so a test can pin it: only when asked AND VRE would have zeroed X/Y.
    bool UAPHeadKeepLeanApplies(int32 CVarValue, bool bPawnRetainsRoomscale)
    {
        return CVarValue != 0 && !bPawnRetainsRoomscale;
    }
}

FAgentMotionController::FAgentMotionController() {}
FAgentMotionController::~FAgentMotionController() { Unregister(); }

void FAgentMotionController::Register()
{
    if (!bRegistered)
    {
        IModularFeatures::Get().RegisterModularFeature(IMotionController::GetModularFeatureName(), this);
        bRegistered = true;
        // Core ticker: once per frame on the game thread, before the world tick, so an injected head
        // is in place when VRE's camera component ticks (and sends it to the server).
        HeadTicker = FTSTicker::GetCoreTicker().AddTicker(FTickerDelegate::CreateRaw(this, &FAgentMotionController::TickHead), 0.f);
    }
}

void FAgentMotionController::Unregister()
{
    if (bRegistered)
    {
        IModularFeatures::Get().UnregisterModularFeature(IMotionController::GetModularFeatureName(), this);
        bRegistered = false;
        if (HeadTicker.IsValid())
        {
            FTSTicker::RemoveTicker(HeadTicker);
            HeadTicker.Reset();
        }
    }
}

int32 FAgentMotionController::PollingSlot()
{
    // The editor sets this to the PIE instance of the world it is ticking (SetPlayInEditorWorld),
    // thread-locally, for the whole tick of that world; INDEX_NONE in a standalone game.
    return UE::GetPlayInEditorID();
}

bool FAgentMotionController::ResolveSlots(const FString& Client, TArray<int32>& OutSlots, FString& OutError)
{
    OutSlots.Reset();
    OutError.Reset();
    if (Client.TrimStartAndEnd().IsEmpty())
    {
        // The DEFAULT client, not "all": the first game world, as every other verb treats it.
        // No game world yet (a pose set before PIE starts) -> client 0, which is what the first
        // PIE client will be.
        // A standalone (-game) world has no PIE instance: its slot is INDEX_NONE, which is also
        // what UE::GetPlayInEditorID() answers there.
        UWorld* W = FAgentWorld::GetActiveGameWorld();
        OutSlots.Add(W ? FAgentWorld::GetClientIndex(W) : 0);
        return true;
    }
    TArray<UWorld*> Worlds;
    if (!FAgentWorld::ResolveClients(Client, Worlds, OutError)) { return false; }
    for (UWorld* W : Worlds)
    {
        OutSlots.AddUnique(FAgentWorld::GetClientIndex(W));
    }
    return OutSlots.Num() > 0;
}

bool FAgentMotionController::SetPose(const FString& Client, EAgentXRHand Hand, const FAgentControllerPose& Pose)
{
    TArray<int32> Slots;
    FString Error;
    if (!ResolveSlots(Client, Slots, Error))
    {
        UE_LOG(LogUAPRuntime, Error, TEXT("InjectXRControllerPose: %s"), *Error);
        return false;
    }
    for (int32 Slot : Slots)
    {
        FHandState& S = HandFor(Clients.FindOrAdd(Slot), Hand);
        S.bActive = true;
        S.Pose = Pose;
        if (Hand == EAgentXRHand::Head) { S.Note.Reset(); }
    }
    return true;
}

bool FAgentMotionController::ClearPose(const FString& Client, EAgentXRHand Hand)
{
    TArray<int32> Slots;
    FString Error;
    if (!ResolveSlots(Client, Slots, Error))
    {
        UE_LOG(LogUAPRuntime, Error, TEXT("ClearXRControllerOverride: %s"), *Error);
        return false;
    }
    for (int32 Slot : Slots)
    {
        if (FClientState* S = Clients.Find(Slot)) { HandFor(*S, Hand).bActive = false; }
    }
    return true;
}

FTransform FAgentMotionController::QuestGripToAim()
{
    // Measured on Quest through Meta's OpenXR runtime, both hands identical (see header).
    return FTransform(FRotator(-60.f, 0.f, 0.f), FVector(7.35f, 0.f, -6.73f));
}

FTransform FAgentMotionController::GripToAimFor(const FClientState& S, EAgentXRHand Hand)
{
    if (Hand == EAgentXRHand::Right)
    {
        return S.RightGripToAim;
    }
    // Mirror across the controller's XZ plane: Y, yaw and roll change sign.
    const FRotator R = S.RightGripToAim.Rotator();
    const FVector L = S.RightGripToAim.GetLocation();
    return FTransform(FRotator(R.Pitch, -R.Yaw, -R.Roll), FVector(L.X, -L.Y, L.Z));
}

// ---- Head pose: write it into the client's pawn the way a tracked HMD would --------------------

namespace
{
    // The VRExpansion camera component, by class NAME: this module must not depend on VRExpansion
    // (uap is shared by projects that may not ship it), and the name is the stable contract.
    UActorComponent* UAPFindReplicatedVRCamera(APawn* Pawn)
    {
        for (UActorComponent* C : Pawn->GetComponents())
        {
            for (const UClass* K = C ? C->GetClass() : nullptr; K; K = K->GetSuperClass())
            {
                if (K->GetFName() == TEXT("ReplicatedVRCameraComponent")) { return C; }
            }
        }
        return nullptr;
    }
}

bool FAgentMotionController::TickHead(float)
{
    TickThrows();
    bool bAny = false;
    for (const TPair<int32, FClientState>& Pair : Clients)
    {
        if (Pair.Value.Head.bActive) { bAny = true; break; }
    }
    if (!bAny) { return true; }

    TArray<UWorld*> Worlds;
    FAgentWorld::GetAllGameWorlds(Worlds);
    for (TPair<int32, FClientState>& Pair : Clients)
    {
        FHandState& Head = Pair.Value.Head;
        if (!Head.bActive || !Head.Pose.bTracked) { continue; }
        UWorld* World = nullptr;
        for (UWorld* W : Worlds)
        {
            if (FAgentWorld::GetClientIndex(W) == Pair.Key) { World = W; break; }
        }
        if (!World && Head.bEverApplied)
        {
            // Its PIE session is gone. Do not carry the head into the next session.
            UE_LOG(LogUAPRuntime, Log, TEXT("xr head pose for client %d dropped: its PIE session ended"), Pair.Key);
            Head = FHandState();
            continue;
        }
        ApplyHead(World, Head);
    }
    return true;
}

void FAgentMotionController::ApplyHead(UWorld* World, FHandState& Head)
{
    if (!World) { Head.Note = TEXT("no game world for this client (PIE not running?)"); return; }
    APlayerController* PC = GEngine ? GEngine->GetFirstLocalPlayerController(World) : nullptr;
    APawn* Pawn = PC ? PC->GetPawn() : nullptr;
    if (!Pawn) { Head.Note = TEXT("this client has no pawn yet"); return; }

    UActorComponent* Cam = Head.Target.Get();
    if (!Cam || Cam->GetOwner() != Pawn)
    {
        Cam = UAPFindReplicatedVRCamera(Pawn);
        Head.Target = Cam;
        Head.ApplyCount = 0;
        if (Cam)
        {
            UE_LOG(LogUAPRuntime, Log, TEXT("xr head pose: driving %s"), *Cam->GetPathName());
        }
    }
    if (!Cam)
    {
        Head.Note = FString::Printf(TEXT("pawn %s has no ReplicatedVRCameraComponent: it is not the VR pawn (possess the VR pawn; `uap input clients` shows each client's pawn)"), *Pawn->GetName());
        return;
    }

    UClass* Cls = Cam->GetClass();
    FStructProperty* TransformProp = CastField<FStructProperty>(Cls->FindPropertyByName(TEXT("ReplicatedCameraTransform")));
    UFunction* OnRep = Cls->FindFunctionByName(TEXT("OnRep_ReplicatedCameraTransform"));
    if (!TransformProp || !OnRep)
    {
        Head.Note = TEXT("ReplicatedVRCameraComponent has no ReplicatedCameraTransform / OnRep_ReplicatedCameraTransform: VRExpansion changed, update uap");
        return;
    }
    void* Rep = TransformProp->ContainerPtrToValuePtr<void>(Cam);
    FStructProperty* PosProp = CastField<FStructProperty>(TransformProp->Struct->FindPropertyByName(TEXT("Position")));
    FStructProperty* RotProp = CastField<FStructProperty>(TransformProp->Struct->FindPropertyByName(TEXT("Rotation")));
    if (!PosProp || !RotProp || PosProp->Struct != TBaseStructure<FVector>::Get() || RotProp->Struct != TBaseStructure<FRotator>::Get())
    {
        Head.Note = TEXT("FBPVRComponentPosRep layout changed (Position/Rotation): VRExpansion changed, update uap");
        return;
    }
    *PosProp->ContainerPtrToValuePtr<FVector>(Rep) = Head.Pose.Position;
    *RotProp->ContainerPtrToValuePtr<FRotator>(Rep) = Head.Pose.Orientation;

    // OnRep places the camera (capsule offset, roomscale) exactly as VRE does for a tracked HMD. Its
    // network smoothing only ever advances on NON-owning copies (UpdateTracking skips it when
    // locally controlled), so on the owner a smoothed OnRep would start a lerp that never finishes:
    // switch smoothing off for this one call.
    FBoolProperty* SmoothProp = CastField<FBoolProperty>(Cls->FindPropertyByName(TEXT("bSmoothReplicatedMotion")));
    const bool bSmooth = SmoothProp ? SmoothProp->GetPropertyValue_InContainer(Cam) : false;
    if (SmoothProp && bSmooth) { SmoothProp->SetPropertyValue_InContainer(Cam, false); }
    Cam->ProcessEvent(OnRep, nullptr);
    if (SmoothProp && bSmooth) { SmoothProp->SetPropertyValue_InContainer(Cam, true); }

    // Opt-in lean: VRE's OnRep zeroed camera X/Y because the pawn does not retain roomscale. Put the
    // injected pose back, so the camera (and anything reading its relative location) sees the lean.
    // A pawn without the property is treated as not retaining, which is what VRE does for a null one.
    bool bRetain = false;
    if (const FBoolProperty* RetainProp = CastField<FBoolProperty>(Pawn->GetClass()->FindPropertyByName(TEXT("bRetainRoomscale"))))
    {
        bRetain = RetainProp->GetPropertyValue_InContainer(Pawn);
    }
    Head.bLeanApplied = false;
    if (UAPHeadKeepLeanApplies(CVarUAPXRHeadKeepLean.GetValueOnGameThread(), bRetain))
    {
        if (USceneComponent* SceneCam = Cast<USceneComponent>(Cam))
        {
            SceneCam->SetRelativeLocationAndRotation(Head.Pose.Position, Head.Pose.Orientation);
            Head.bLeanApplied = true;
        }
    }

    ++Head.ApplyCount;
    Head.bEverApplied = true;
    Head.Note.Reset();
}

// ---- Throw: move a hand along a line over a few frames, release the grip on the last ---------

namespace
{
    FString UAPThrowGripKey(EAgentXRHand Hand, const TCHAR* Suffix)
    {
        return FString::Printf(TEXT("OculusTouch_%s_Grip_%s"), Hand == EAgentXRHand::Left ? TEXT("Left") : TEXT("Right"), Suffix);
    }

    UWorld* UAPThrowWorldForSlot(int32 Slot)
    {
        TArray<UWorld*> Worlds;
        FAgentWorld::GetAllGameWorlds(Worlds);
        for (UWorld* W : Worlds)
        {
            if (FAgentWorld::GetClientIndex(W) == Slot) { return W; }
        }
        return nullptr;
    }

    FString UAPVecJsonFwd(const FVector& V)
    {
        return FString::Printf(TEXT("[%.3f,%.3f,%.3f]"), V.X, V.Y, V.Z);
    }

    FString UAPThrowEsc(const FString& S)
    {
        return S.Replace(TEXT("\\"), TEXT("\\\\")).Replace(TEXT("\""), TEXT("\\\""));
    }

    FString UAPThrowRefuse(const FString& Why)
    {
        UE_LOG(LogUAPRuntime, Warning, TEXT("ThrowXRController refused: %s"), *Why);
        return FString::Printf(TEXT("{\"ok\":false,\"status\":\"refused\",\"error\":\"%s\"}"), *UAPThrowEsc(Why));
    }
}

FString FAgentMotionController::ThrowJson(const FString& Client, EAgentXRHand Hand, const FVector& Velocity, int32 Frames, bool bWorldSpace)
{
    if (Hand == EAgentXRHand::Head) { return UAPThrowRefuse(TEXT("a throw is a controller motion: Hand must be Left or Right")); }
    if (Client.TrimStartAndEnd().Equals(TEXT("all"), ESearchCase::IgnoreCase)) { return UAPThrowRefuse(TEXT("throw drives ONE client: name it with --client N")); }
    TArray<int32> Slots;
    FString Error;
    if (!ResolveSlots(Client, Slots, Error) || Slots.Num() != 1) { return UAPThrowRefuse(Error.IsEmpty() ? TEXT("no such client") : Error); }
    const int32 Slot = Slots[0];
    if (Velocity.IsNearlyZero()) { return UAPThrowRefuse(TEXT("velocity is zero: nothing to throw with")); }
    Frames = FMath::Clamp(Frames, 2, 120);

    FClientState* CS = Clients.Find(Slot);
    FHandState* HS = CS ? &CS->Hands[(int32)Hand] : nullptr;
    if (!HS || !HS->bActive || !HS->Pose.bTracked)
    {
        return UAPThrowRefuse(TEXT("this hand has no injected tracked pose: put it on the item first (`uap xr reach <hand> <item>`), then `uap xr grip <hand> --seconds N`, then throw"));
    }
    UWorld* World = UAPThrowWorldForSlot(Slot);
    if (!World) { return UAPThrowRefuse(TEXT("no game world for this client (PIE not running?)")); }
    for (const FThrowRun& R : Throws)
    {
        if (R.Slot == Slot && R.Hand == Hand && !R.bDone) { return UAPThrowRefuse(TEXT("a throw is already running on this hand")); }
    }

    const float WorldDt = World->GetDeltaSeconds() > KINDA_SMALL_NUMBER ? World->GetDeltaSeconds() : (1.f / 60.f);
    const double Need = Frames * WorldDt + 0.3;
    const FString AxisKey = UAPThrowGripKey(Hand, TEXT("Axis"));
    const FString ClickKey = UAPThrowGripKey(Hand, TEXT("Click"));
    float Remaining = -1.f;
    {
        TArray<FAgentHeldInputInfo> Held;
        FAgentInput::GetHeld(Held);
        for (const FAgentHeldInputInfo& H : Held)
        {
            if (H.Client == Slot && (H.Key == AxisKey || H.Key == ClickKey)) { Remaining = FMath::Max(Remaining, H.RemainingSeconds); }
        }
    }
    if (Remaining < Need)
    {
        return UAPThrowRefuse(FString::Printf(TEXT("the %s grip is %s: the throw needs it held for about %.2f s so the release lands on the last frame (a one-second CLI round trip is lost first). Run `uap xr grip %s --seconds 6` right before the throw"),
            Hand == EAgentXRHand::Left ? TEXT("left") : TEXT("right"),
            Remaining < 0.f ? TEXT("not held") : *FString::Printf(TEXT("held only %.2f s more"), Remaining),
            Need, Hand == EAgentXRHand::Left ? TEXT("left") : TEXT("right")));
    }

    FVector VelTracking = Velocity;
    if (bWorldSpace)
    {
        APlayerController* PC = GEngine ? GEngine->GetFirstLocalPlayerController(World) : nullptr;
        APawn* Pawn = PC ? PC->GetPawn() : nullptr;
        if (!Pawn) { return UAPThrowRefuse(TEXT("world-space velocity needs this client's pawn (none yet); pass --tracking for a tracking-space velocity")); }
        // Tracking space is the pawn's frame: yaw only (a VR pawn does not pitch or roll its origin).
        VelTracking = FRotator(0.f, Pawn->GetActorRotation().Yaw, 0.f).UnrotateVector(Velocity);
    }

    // Drop an older finished run of this hand: one record per hand.
    Throws.RemoveAll([&](const FThrowRun& R) { return R.Slot == Slot && R.Hand == Hand; });
    FThrowRun Run;
    Run.Slot = Slot;
    Run.Hand = Hand;
    Run.VelTracking = VelTracking;
    Run.Start = HS->Pose.Position;
    Run.End = HS->Pose.Position;
    Run.Frames = Frames;
    Run.Status = TEXT("running");
    Throws.Add(Run);
    UE_LOG(LogUAPRuntime, Log, TEXT("xr throw: client %d %s start %s vel(tracking) %s cm/s over %d frames (dt %.4f, grip held %.2f s)"),
        Slot, Hand == EAgentXRHand::Left ? TEXT("left") : TEXT("right"), *Run.Start.ToString(), *VelTracking.ToString(), Frames, WorldDt, Remaining);
    return FString::Printf(TEXT("{\"ok\":true,\"status\":\"started\",\"client\":%d,\"hand\":\"%s\",\"frames\":%d,\"frame_dt\":%.5f,\"vel_tracking\":%s,\"start\":%s,\"grip_hold_remaining\":%.2f}"),
        Slot, Hand == EAgentXRHand::Left ? TEXT("left") : TEXT("right"), Frames, WorldDt,
        *UAPVecJsonFwd(VelTracking), *UAPVecJsonFwd(Run.Start), Remaining);
}

void FAgentMotionController::TickThrows()
{
    for (FThrowRun& Run : Throws)
    {
        if (Run.bDone) { continue; }
        UWorld* World = UAPThrowWorldForSlot(Run.Slot);
        FClientState* CS = Clients.Find(Run.Slot);
        FHandState* HS = CS ? &CS->Hands[(int32)Run.Hand] : nullptr;
        if (!World || !HS || !HS->bActive)
        {
            Run.bDone = true;
            Run.Status = World ? TEXT("aborted: the hand's injected pose was cleared mid-throw") : TEXT("aborted: the PIE session ended mid-throw");
            continue;
        }
        const float Dt = FMath::Max(World->GetDeltaSeconds(), 1.f / 240.f);
        HS->Pose.Position += Run.VelTracking * Dt;
        Run.End = HS->Pose.Position;
        if (Run.Step < Run.Frames) { Run.MotionSeconds += Dt; }
        if (Run.Step == Run.Frames - 1)
        {
            // The last motion frame: the hand is moving at full speed as the grip opens. The axis
            // goes to 0 on the hold ticker's next frame, the click is dropped now.
            FAgentWorld::FScope Scope(World);
            FAgentInput::ReleaseHeld(FKey(*UAPThrowGripKey(Run.Hand, TEXT("Click"))));
            FAgentInput::ReleaseHeld(FKey(*UAPThrowGripKey(Run.Hand, TEXT("Axis"))));
            Run.ReleaseFrame = Run.Step;
            Run.ReleaseWorldTime = World->GetTimeSeconds();
            UE_LOG(LogUAPRuntime, Log, TEXT("xr throw: client %d %s grip released on frame %d at pos %s (world t=%.3f, hand speed %.0f cm/s tracking)"),
                Run.Slot, Run.Hand == EAgentXRHand::Left ? TEXT("left") : TEXT("right"), Run.Step, *Run.End.ToString(), Run.ReleaseWorldTime, Run.VelTracking.Size());
        }
        ++Run.Step;
        if (Run.Step >= Run.Frames + ThrowFollowFrames)
        {
            Run.bDone = true;
            Run.Status = TEXT("done");
        }
    }
}

FString FAgentMotionController::ThrowRunsJson(int32 Slot) const
{
    FString Out;
    for (const FThrowRun& R : Throws)
    {
        if (R.Slot != Slot) { continue; }
        Out += FString::Printf(TEXT("%s{\"hand\":\"%s\",\"status\":\"%s\",\"frames\":%d,\"frames_driven\":%d,\"release_frame\":%d,\"release_world_time\":%.4f,\"motion_seconds\":%.5f,\"vel_tracking\":%s,\"start\":%s,\"end\":%s}"),
            Out.IsEmpty() ? TEXT("") : TEXT(","),
            R.Hand == EAgentXRHand::Left ? TEXT("left") : TEXT("right"),
            *UAPThrowEsc(R.Status), R.Frames, R.Step, R.ReleaseFrame, R.ReleaseWorldTime, R.MotionSeconds,
            *UAPVecJsonFwd(R.VelTracking), *UAPVecJsonFwd(R.Start), *UAPVecJsonFwd(R.End));
    }
    return Out;
}

FName FAgentMotionController::GetMotionControllerDeviceTypeName() const { return GAgentMCDeviceType; }

bool FAgentMotionController::ResolveHand(const FName MotionSource, int32& OutIndex, bool& bOutAim)
{
    const FString S = MotionSource.ToString();
    bOutAim = false;
    if (S.Equals(TEXT("Left"), ESearchCase::IgnoreCase) || S.Equals(TEXT("LeftHand"), ESearchCase::IgnoreCase) || S.Equals(TEXT("LeftGrip"), ESearchCase::IgnoreCase))
    {
        OutIndex = (int32)EAgentXRHand::Left; return true;
    }
    if (S.Equals(TEXT("LeftAim"), ESearchCase::IgnoreCase))
    {
        OutIndex = (int32)EAgentXRHand::Left; bOutAim = true; return true;
    }
    if (S.Equals(TEXT("Right"), ESearchCase::IgnoreCase) || S.Equals(TEXT("RightHand"), ESearchCase::IgnoreCase) || S.Equals(TEXT("RightGrip"), ESearchCase::IgnoreCase))
    {
        OutIndex = (int32)EAgentXRHand::Right; return true;
    }
    if (S.Equals(TEXT("RightAim"), ESearchCase::IgnoreCase))
    {
        OutIndex = (int32)EAgentXRHand::Right; bOutAim = true; return true;
    }
    return false;
}

bool FAgentMotionController::Query(const FClientState& State, const FName MotionSource, FRotator& OutOrientation, FVector& OutPosition) const
{
    int32 Idx;
    bool bAim;
    if (!ResolveHand(MotionSource, Idx, bAim) || !State.Hands[Idx].bActive) { return false; }
    OutOrientation = State.Hands[Idx].Pose.Orientation;
    OutPosition = State.Hands[Idx].Pose.Position;
    if (bAim && State.bAimEmulation)
    {
        // Aim = GripToAim expressed in the grip frame, then the grip pose (UE order: A * B applies A first).
        const FTransform Grip(OutOrientation, OutPosition);
        const FTransform Aim = GripToAimFor(State, (EAgentXRHand)Idx) * Grip;
        OutOrientation = Aim.Rotator();
        OutPosition = Aim.GetLocation();
    }
    return State.Hands[Idx].Pose.bTracked;
}

bool FAgentMotionController::QueryForSlot(int32 Slot, const FName MotionSource, FRotator& OutOrientation, FVector& OutPosition) const
{
    const FClientState* S = Clients.Find(Slot);
    return S && Query(*S, MotionSource, OutOrientation, OutPosition);
}

bool FAgentMotionController::GetControllerOrientationAndPosition(const int32, const FName MotionSource, FRotator& OutOrientation, FVector& OutPosition, float) const
{
    // Off the game thread (the render thread's late update) there is no way to tell which client
    // is asking, and answering with another client's pose would move the wrong hand on screen.
    // Answer false: the component keeps the pose its game-thread poll already gave it.
    if (!IsInGameThread()) { return false; }
    return QueryForSlot(PollingSlot(), MotionSource, OutOrientation, OutPosition);
}

bool FAgentMotionController::GetControllerOrientationAndPosition(const int32 ControllerIndex, const FName MotionSource, FRotator& OutOrientation, FVector& OutPosition, bool& OutbProvidedLinearVelocity, FVector& OutLinearVelocity, bool& OutbProvidedAngularVelocity, FVector& OutAngularVelocityAsAxisAndLength, bool& OutbProvidedLinearAcceleration, FVector& OutLinearAcceleration, float WorldToMetersScale) const
{
    OutbProvidedLinearVelocity = false;
    OutbProvidedAngularVelocity = false;
    OutbProvidedLinearAcceleration = false;
    OutLinearVelocity = FVector::ZeroVector;
    OutAngularVelocityAsAxisAndLength = FVector::ZeroVector;
    OutLinearAcceleration = FVector::ZeroVector;
    return GetControllerOrientationAndPosition(ControllerIndex, MotionSource, OutOrientation, OutPosition, WorldToMetersScale);
}

bool FAgentMotionController::GetControllerOrientationAndPositionForTime(const int32 ControllerIndex, const FName MotionSource, FTimespan, bool& OutTimeWasUsed, FRotator& OutOrientation, FVector& OutPosition, bool& OutbProvidedLinearVelocity, FVector& OutLinearVelocity, bool& OutbProvidedAngularVelocity, FVector& OutAngularVelocityAsAxisAndLength, bool& OutbProvidedLinearAcceleration, FVector& OutLinearAcceleration, float WorldToMetersScale) const
{
    OutTimeWasUsed = false;
    return GetControllerOrientationAndPosition(ControllerIndex, MotionSource, OutOrientation, OutPosition, OutbProvidedLinearVelocity, OutLinearVelocity, OutbProvidedAngularVelocity, OutAngularVelocityAsAxisAndLength, OutbProvidedLinearAcceleration, OutLinearAcceleration, WorldToMetersScale);
}

ETrackingStatus FAgentMotionController::GetControllerTrackingStatus(const int32, const FName MotionSource) const
{
    int32 Idx;
    bool bAim;
    if (!ResolveHand(MotionSource, Idx, bAim)) { return ETrackingStatus::NotTracked; }
    if (!IsInGameThread())
    {
        // The render thread cannot name its client and must not touch the game-thread-owned
        // Clients map. It only ever polls a component whose game-thread poll SUCCEEDED (so that
        // component is tracked), and its position poll above answers false, so Tracked is the
        // truthful value to leave in CurrentTrackingStatus.
        return ETrackingStatus::Tracked;
    }
    const FClientState* S = Clients.Find(PollingSlot());
    if (S && S->Hands[Idx].bActive && S->Hands[Idx].Pose.bTracked)
    {
        return ETrackingStatus::Tracked;
    }
    return ETrackingStatus::NotTracked;
}

void FAgentMotionController::EnumerateSources(TArray<FMotionControllerSource>& SourcesOut) const
{
    SourcesOut.Add(FMotionControllerSource(TEXT("Left")));
    SourcesOut.Add(FMotionControllerSource(TEXT("Right")));
}

float FAgentMotionController::GetCustomParameterValue(const FName, FName, bool& bOutValueFound) const
{
    bOutValueFound = false;
    return 0.f;
}

bool FAgentMotionController::GetHandJointPosition(const FName, int, FVector&) const
{
    return false;
}

static FString UAPVecJson(const FVector& V)
{
    return FString::Printf(TEXT("[%.3f,%.3f,%.3f]"), V.X, V.Y, V.Z);
}

static FString UAPRotJson(const FRotator& R)
{
    // Named, because the order of a bare triple is exactly what gets confused (Python's
    // unreal.Rotator takes roll, pitch, yaw; FRotator takes pitch, yaw, roll).
    return FString::Printf(TEXT("{\"pitch\":%.3f,\"yaw\":%.3f,\"roll\":%.3f}"), R.Pitch, R.Yaw, R.Roll);
}

// One client -> its own object (already carries "client"); several -> {"ok":true,"clients":[...]}.
static FString UAPPerClientJson(const TArray<int32>& Slots, TFunctionRef<FString(int32)> One)
{
    if (Slots.Num() == 1) { return One(Slots[0]); }
    FString Joined;
    for (int32 I = 0; I < Slots.Num(); ++I)
    {
        Joined += (I ? TEXT(",") : TEXT("")) + One(Slots[I]);
    }
    return FString::Printf(TEXT("{\"ok\":true,\"clients\":[%s]}"), *Joined);
}

static FString UAPXRRefusalJson(const FString& Error)
{
    FString Esc = Error.Replace(TEXT("\\"), TEXT("\\\\")).Replace(TEXT("\""), TEXT("\\\""));
    return FString::Printf(TEXT("{\"ok\":false,\"error\":\"%s\"}"), *Esc);
}

FString FAgentMotionController::OneClientAimJson(int32 Slot, bool bEnabled, const FVector& GripToAimLocation, const FRotator& GripToAimRotation)
{
    const bool bDefault = GripToAimLocation.IsNearlyZero() && GripToAimRotation.IsNearlyZero();
    const FTransform Delta = bDefault ? QuestGripToAim() : FTransform(GripToAimRotation, GripToAimLocation);
    FClientState& S = Clients.FindOrAdd(Slot);
    S.bAimEmulation = bEnabled;
    S.RightGripToAim = Delta;
    const FTransform L = GripToAimFor(S, EAgentXRHand::Left);
    return FString::Printf(TEXT("{\"ok\":true,\"client\":%d,\"aim_emulation\":%s,\"delta_source\":\"%s\",\"right_grip_to_aim\":{\"loc\":%s,\"rot\":%s},\"left_grip_to_aim\":{\"loc\":%s,\"rot\":%s}}"),
        Slot,
        bEnabled ? TEXT("true") : TEXT("false"),
        bDefault ? TEXT("quest_default") : TEXT("caller"),
        *UAPVecJson(Delta.GetLocation()), *UAPRotJson(Delta.Rotator()),
        *UAPVecJson(L.GetLocation()), *UAPRotJson(L.Rotator()));
}

FString FAgentMotionController::SetAimEmulationJson(const FString& Client, bool bEnabled, const FVector& GripToAimLocation, const FRotator& GripToAimRotation)
{
    TArray<int32> Slots;
    FString Error;
    if (!ResolveSlots(Client, Slots, Error)) { return UAPXRRefusalJson(Error); }
    return UAPPerClientJson(Slots, [&](int32 Slot) { return OneClientAimJson(Slot, bEnabled, GripToAimLocation, GripToAimRotation); });
}

FString FAgentMotionController::OneClientStateJson(int32 Slot) const
{
    static const FClientState Empty;
    const FClientState* Found = Clients.Find(Slot);
    const FClientState& State = Found ? *Found : Empty;
    FString HandsJson;
    for (int32 I = 0; I < 2; ++I)
    {
        const FHandState& H = State.Hands[I];
        FString Entry = FString::Printf(TEXT("\"%s\":{\"active\":%s,\"tracked\":%s,\"grip\":{\"pos\":%s,\"rot\":%s}"),
            I == 0 ? TEXT("left") : TEXT("right"),
            H.bActive ? TEXT("true") : TEXT("false"),
            (H.bActive && H.Pose.bTracked) ? TEXT("true") : TEXT("false"),
            *UAPVecJson(H.Pose.Position), *UAPRotJson(H.Pose.Orientation));
        if (H.bActive)
        {
            // What THIS client's controller answers for "<Hand>Aim" right now (== grip when emulation is off).
            FRotator AimRot;
            FVector AimPos;
            Query(State, I == 0 ? FName(TEXT("LeftAim")) : FName(TEXT("RightAim")), AimRot, AimPos);
            Entry += FString::Printf(TEXT(",\"aim\":{\"pos\":%s,\"rot\":%s}"), *UAPVecJson(AimPos), *UAPRotJson(AimRot));
        }
        Entry += TEXT("}");
        HandsJson += (I ? TEXT(",") : TEXT("")) + Entry;
    }
    const FTransform R = GripToAimFor(State, EAgentXRHand::Right);
    const FHandState& Hd = State.Head;
    const UActorComponent* HeadTarget = Hd.Target.Get();
    const FString HeadTargetJson = HeadTarget ? FString::Printf(TEXT("\"%s\""), *HeadTarget->GetPathName().Replace(TEXT("\\"), TEXT("\\\\")).Replace(TEXT("\""), TEXT("\\\""))) : FString(TEXT("null"));
    const FString HeadNoteJson = Hd.Note.Replace(TEXT("\\"), TEXT("\\\\")).Replace(TEXT("\""), TEXT("\\\""));
    const FString HeadJson = FString::Printf(TEXT("{\"active\":%s,\"tracked\":%s,\"pos\":%s,\"rot\":%s,\"applied_to\":%s,\"apply_count\":%d,\"keep_lean\":%s,\"note\":\"%s\"}"),
        Hd.bActive ? TEXT("true") : TEXT("false"),
        (Hd.bActive && Hd.Pose.bTracked) ? TEXT("true") : TEXT("false"),
        *UAPVecJson(Hd.Pose.Position), *UAPRotJson(Hd.Pose.Orientation),
        *HeadTargetJson, Hd.ApplyCount, Hd.bLeanApplied ? TEXT("true") : TEXT("false"), *HeadNoteJson);
    return FString::Printf(TEXT("{\"ok\":true,\"client\":%d,\"registered\":%s,\"aim_emulation\":%s,\"right_grip_to_aim\":{\"loc\":%s,\"rot\":%s},\"hands\":{%s},\"head\":%s,\"throws\":[%s],\"note\":\"%s\"}"),
        Slot,
        bRegistered ? TEXT("true") : TEXT("false"),
        State.bAimEmulation ? TEXT("true") : TEXT("false"),
        *UAPVecJson(R.GetLocation()), *UAPRotJson(R.Rotator()),
        *HandsJson, *HeadJson, *ThrowRunsJson(Slot),
        State.bAimEmulation
            ? TEXT("aim pose EMULATED: <Hand>Aim = grip_to_aim * grip")
            : TEXT("aim pose NOT emulated: <Hand>Aim == grip (a real runtime differs; Quest is pitch -60)"));
}

FString FAgentMotionController::StateJson(const FString& Client) const
{
    TArray<int32> Slots;
    FString Error;
    if (!ResolveSlots(Client, Slots, Error)) { return UAPXRRefusalJson(Error); }
    return UAPPerClientJson(Slots, [this](int32 Slot) { return OneClientStateJson(Slot); });
}

bool FAgentMotionController::KeyContradictsHand(EAgentXRHand Hand, const FString& ButtonKeyName)
{
    if (Hand == EAgentXRHand::Head) { return true; }   // a head has no buttons
    const bool bNamesLeft = ButtonKeyName.Contains(TEXT("_Left_"), ESearchCase::IgnoreCase);
    const bool bNamesRight = ButtonKeyName.Contains(TEXT("_Right_"), ESearchCase::IgnoreCase);
    return (Hand == EAgentXRHand::Right && bNamesLeft) || (Hand == EAgentXRHand::Left && bNamesRight);
}
