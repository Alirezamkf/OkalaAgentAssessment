export interface AssessmentInteractionSignals {
  backendPermitted: boolean;
  internetAvailable: boolean;
  webcamReady: boolean;
  screenReady: boolean;
  resuming: boolean;
}

export function isAssessmentInteractionAllowed(
  state: AssessmentInteractionSignals | null | undefined,
): boolean;

export function terminalStateCopy(status: string | null | undefined): {
  title: string;
  description: string;
};
