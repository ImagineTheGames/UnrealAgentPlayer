#pragma once

#include "CoreMinimal.h"

/**
 * Press a WORLD-SPACE widget (UWidgetComponent, Plane geometry) -- a VR menu kiosk, a wrist
 * panel, a hub board -- with no headset, no motion controller and no OS input [17tm467hjmt].
 *
 * Why it exists: `click` / `read-ui` work on the viewport's 2D Slate layer. A world-space menu
 * lives on a UWidgetComponent's own virtual window, so a viewport click hits nothing
 * (hit=""), `nav` focuses nothing, and on the flat pawn there are no motion-controller lasers
 * for `xr pose` to move. A laser press is nothing but UWidgetInteractionComponent::
 * PressPointerKey / ReleasePointerKey aimed at a point on the widget plane, so this verb makes
 * its OWN interaction component (on a transient helper actor, virtual user index 9, never one
 * of the game's 5/6), aims it at the centre of the widget that reads Label, and sends the same
 * press/release pair. The widget therefore runs its real hover + OnClicked path.
 *
 * Action "list": every visible, laid-out text on every visible Plane widget component, ordered
 * top-to-bottom per component, with its component name and widget-space point. Label ignored.
 * Action "click" (default): press+release at the centre of the match. Action "hover": aim only.
 * Label matches a TextBlock's text, or a widget's object name, case-insensitively. More than one
 * match is REFUSED unless Index picks one (the order `list` prints). Nothing is injected on a
 * refusal. Index is a string so that "omitted" is distinguishable from 0.
 */
class UNREALAGENTPLAYERRUNTIME_API FAgentWorldWidget
{
public:
    static FString ClickJson(const FString& Label, const FString& IndexStr, const FString& Action);
};
