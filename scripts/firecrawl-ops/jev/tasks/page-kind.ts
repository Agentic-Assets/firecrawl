export const pageKind = {
  questions: {
    documentationKind: {
      type: "choice",
      instructions: "Classify the page by its primary purpose using the normalized documentation signals.",
      criteria: {
        guide: "Walks the reader through completing a task. Parameter tables can appear as supporting material.",
        reference: "Documents interface parameters or values as its main purpose. Examples can supplement the specifications.",
        releaseNotes: "Describes changes organized around software versions or releases.",
        ambiguous: "Signals are missing, conflicting, or suggest several equally plausible purposes.",
      },
    },
    evidenceSupportsRouting: {
      type: "boolean",
      instructions: "Is there enough evidence to suggest a single documentation category?",
      criteria: {
        true: "The signals support one clear primary purpose for the page.",
        false: "The clues are insufficient or conflict about the page's primary purpose.",
      },
    },
  },
  project(input: unknown): Record<string, string | number | boolean | null> {
    if (typeof input !== "object" || input === null || Array.isArray(input)) {
      throw new TypeError("Expected a documentation page observation object");
    }

    const {
      declaredKind,
      hasProceduralSteps,
      hasParameterTable,
      hasVersionedChanges,
    } = input as Record<string, unknown>;

    if (
      declaredKind !== "guide" && declaredKind !== "reference" &&
      declaredKind !== "releaseNotes" && declaredKind !== "unknown"
    ) {
      throw new TypeError("Invalid declaredKind");
    }
    if (typeof hasProceduralSteps !== "boolean") throw new TypeError("Invalid hasProceduralSteps");
    if (typeof hasParameterTable !== "boolean") throw new TypeError("Invalid hasParameterTable");
    if (typeof hasVersionedChanges !== "boolean") throw new TypeError("Invalid hasVersionedChanges");

    return {
      declaredKind,
      hasProceduralSteps,
      hasParameterTable,
      hasVersionedChanges,
    };
  },
} as const;
