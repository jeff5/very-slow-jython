// Copyright (c)2026 Jython Developers.
// Licensed to PSF under a contributor agreement.
/**
 * The Very Slow Jython rt4 core classes and API.
 *
 * The intention for the core module (jython-core JAR) is that it
 * contain all that a developer would depend on to embed Jython or write
 * an extension module, mixing their own Java and Python code. It will
 * export several packages as API (and keep some packages to itself).
 */
module uk.co.farowl.rt4core {
    // exports uk.co.farowl.vsj4.util;
    exports uk.co.farowl.vsj4.core;
    exports uk.co.farowl.vsj4.support;
    exports uk.co.farowl.vsj4.stringlib;
    exports uk.co.farowl.vsj4.types;

    requires transitive org.slf4j;
    requires org.objectweb.asm;
    requires org.objectweb.asm.tree;
}
