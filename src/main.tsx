import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { AppDrawGuard } from "./features/workspace/DrawFailure";
import "./styles.css";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <AppDrawGuard>
      <App />
    </AppDrawGuard>
  </StrictMode>,
);
