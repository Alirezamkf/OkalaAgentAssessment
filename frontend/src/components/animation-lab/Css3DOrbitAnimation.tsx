import { comparisonWords } from "../portal/comparison-content";
import "@/styles/animation-lab/css-3d-orbit.css";

export default function Css3DOrbitAnimation() {
  return (
    <div className="css-3d-orbit" aria-hidden="true">
      <div className="css-3d-orbit__ring css-3d-orbit__ring--back">
        <span>{comparisonWords[0]}</span>
        <span>{comparisonWords[1]}</span>
      </div>
      <div className="css-3d-orbit__ring css-3d-orbit__ring--middle">
        <span>{comparisonWords[2]}</span>
        <span>{comparisonWords[3]}</span>
      </div>
      <div className="css-3d-orbit__ring css-3d-orbit__ring--front">
        <i />
        <i />
      </div>
    </div>
  );
}
