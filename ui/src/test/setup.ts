import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";

afterEach(() => cleanup());

// jsdom lacks these browser APIs that the app touches.
if (!("scrollIntoView" in Element.prototype)) {
  Object.defineProperty(Element.prototype, "scrollIntoView", { value: () => {}, writable: true });
}

// React Flow measures nodes with ResizeObserver and reads transforms with DOMMatrixReadOnly.
if (!("ResizeObserver" in globalThis)) {
  class ResizeObserverStub {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  Object.defineProperty(globalThis, "ResizeObserver", { value: ResizeObserverStub, writable: true });
}
if (!("DOMMatrixReadOnly" in globalThis)) {
  class DOMMatrixStub {
    m22 = 1;
    constructor(transform?: string) {
      const scale = transform?.match(/scale\(([0-9.]+)\)/);
      if (scale) this.m22 = Number(scale[1]);
    }
  }
  Object.defineProperty(globalThis, "DOMMatrixReadOnly", { value: DOMMatrixStub, writable: true });
}

// framer-motion's height animation calls window.scrollTo, which jsdom does not implement.
Object.defineProperty(window, "scrollTo", { value: () => {}, writable: true });
