#! /usr/bin/env python3
"""
Generate Java type definitions from an ASDL description.

The code is based on asdl_c.py but has been made specific to Java,
first in Tobias Kohn's Java-pegen project, and later here for use
in Jython.
"""

from argparse import ArgumentParser
from contextlib import AbstractContextManager
from typing import Callable, Optional
from pathlib import Path
import itertools

import sys

import asdl

from codegen.javagen import (
    JavaClass,
    JavaClassOrInterface,
    JavaContext,
    JavaField,
    JavaMethod,
    JavaPackage,
    JavaType,
    JavaVariable,
    default_value_for_java_type,
    reserved_name,
)
from codegen.javagen import JAVA_PRIMITIVES, PUBLIC, LIST, LIST_IMPL
from codegen.pegtypes import (
    JavaPseudoEnum,
    JavaVisitor,
    JavaVisitorInterface,
)

from codegen.cache import CodeTranslationCache, function_encoder, function_decoder


# Default values for the command line arguments
CORE_PACKAGE = 'org.python.core'  # --core-package option default
# --ast-package option supersedes
AST_PACKAGE = 'org.python.internal.ast'
BASE_TYPE = 'AST'  # all non-enum AST classes extend this class
OUTPUT_DIR = 'build/generated/sources/pegen/java/main'  # --output-dir default


def to_java_name(name: str, *, prefix=None,
                 start_with_upper: Optional[bool] = None,
                 suffix=None) -> str:
    """
    Translate ASDL/Python identifier in 'snake case' to 'camel case'.

    Options allow the caller to specify a prefix and a suffix on the
    name. `start_with_upper`, if given and not None, determines the
    case of the first letter of the result (after the optional prefix).
    Letters following '_' in the original are made uppercase.

    If the final result would be a reserved word (Java keywords and
    some others), an underscore `_` will be appended.
    """
    def add(s:str, m:Callable[[str], str]):
            """Apply m to first letter of s and add to segments"""
            r = m(c:=s[0])
            if r == c:
                # Add s unchanged
                segments.append(s)
            else:
                # Add initial letter transformed and rest of s (if any)
                segments.append(r)
                if len(s) > 1:
                    segments.append(s[1:])

    segments = []  # parts to concatenate finally

    if prefix is not None:
        segments.append(prefix)

    first_segment = True
    for s in name.split('_'):
        if s:
            if first_segment and start_with_upper is not None:
                # start_with_upper decides case of first letter
                add(s, str.upper if start_with_upper else str.lower)
            else:
                # everywhere else we capitalise
                add(s, str.upper)
        first_segment = False

    if suffix is not None:
        segments.append(suffix)

    # Concatenate and keyword check
    java_name = ''.join(segments)
    if reserved_name(java_name) or java_name in JavaPackage.JAVA_UTIL:
        java_name += '_'
    return java_name


class AsdlJavaContext(JavaContext):
    """Context for Java code generation (in asdl_java)

    An instance holds a root path for the generated Java files,
    plus the package names needed to read or create those files.
    """

    def __init__(self, dest_path: Path,
                 core_package: str, ast_package: str, base_type: str,
                 input_maps: Path, output_maps: Path,
                 generator: str):
        """Create context for Java code generation

        This configures the process of converting ASDL to Java AST
        types and a subsequent compiler-generator process, with
        package locations and code generation apparatus.

        It also specifies where to place metadata that is useful in
        correlating names in CPython with names in the generated
        Java. That information is important for translating actions
        written in C (the actions in Python.gram) to Java, perhaps
        mechanically, if it could be done reliably.

        Args:
            dest_path (Path): Path for the generated code directory
                Java files are placed at dest_path / java / package
            core_package (string): package name of Jython core classes
            ast_package (string): package name of AST classes
            base_type (string): name of base class of AST classes
            input_maps (Path): (directory) of C-Java maps to read
            output_maps (Path): (directory) for C-Java maps to write
            generator (string): a string from which to deduce the tool
                used to create files. Usually __file__ will do.
        """
        super().__init__()
        self.dest_path = dest_path

        self.core_package = self.add_package(JavaPackage(core_package))
        self.ast_package = self.add_package(JavaPackage(ast_package))
        self.base_type = JavaClass(base_type, PUBLIC)

        self.generator = AsdlJavaContext._generator_name(generator)
        self._ast_path = None  # meaning not computed/created

        # Symbol table NamingVisitor fills and DefiningVisitor uses:
        self.asdl_java_map: dict[str, JavaType] = dict()

        # NamingVisitor initialises C-Java translations from here:
        self.input_maps = input_maps
        # ...and writes updated C-Java translations here:
        self.output_maps = output_maps

    @staticmethod
    def _generator_name(generator: Optional[str]) -> Optional[str]:
        """Deduce short name for program/module from path (e.g. __file__)

        This gets used in the "generated by ..." comment of the code. The
        short name is a path, including the containing package names,
        relative to the library that apparently contains it.
        """
        if generator:
            try:
                path = Path(generator).resolve()  # in full
                if path.stem == '__main__':
                    # tool is __main__ of package: use package
                    path = path.parent
                # will compute containing library
                location = path.parent
                while (location / '__init__.py').exists():
                    location = location.parent
                path = path.relative_to(location)
                return '/'.join(path.with_suffix('').parts)
            except FileNotFoundError:
                # Assume a non-file name is being used
                return generator
        else:
            return None

    def get_package_path(self) -> Path:
        """Get path for AST generated source directory (and create)"""
        if not self._ast_path:
            self._ast_path = self.dest_path.joinpath(
                *self.ast_package.name.split('.'))
            self._ast_path.mkdir(parents=True, exist_ok=True)
        return self._ast_path

    def write_ast_package(self):
        """
        Writes all generated Java-classes in pkg to disk.
        """
        path = self.get_package_path()
        for type in self.ast_package.types.values():
            type.save_to_file(path, self.generator)


def get_c_type(name):
    """Return a string for the C name of the type.

    This function special cases the default types provided by asdl.
    """
    if name in asdl.builtin_types:
        return name
    else:
        return "%s_ty" % name


def is_simple(sum_type):
    """Return True if a sum is simple.

    A sum is simple if its types have no fields and the sum itself
    has no attributes. The sum type is mapped to an enum in Java.
    Instances are the values of the enum and are singletons when
    propagated to the Python level in the _ast module, e.g.
    unaryop = Invert | Not | UAdd | USub
    """

    return not (
        sum_type.attributes or
            any(constructor.fields for constructor in sum_type.types)
    )


class NamingVisitor(asdl.VisitorBase):
    """
    Visitor to survey the names used for AST elements.

    We survey the types defined (and constructor names), to
    ensure we encounter them before the fields or attributes that
    may use these types.
    
    In fact, we do more than collect the names: we create type objects
    (instances of JavaType) that will eventually describe the Java
    implementation of each type of AST node. This is because when we
    encounter them in a second pass, as an argument/field we shall
    need the type of the object itself. At this stage, there is little
    more to those objects than a name.
    """

    # ASDL's 4 built in types are: identifier, string, int, and constant
    _ASDL_JAVA_TYPE = dict(
        identifier = JavaPackage.JAVA_LANG['String'],
        string = JavaPackage.JAVA_LANG['String'],
        int = JAVA_PRIMITIVES['int'].primitive,
        constant = JavaPackage.JAVA_LANG['Object'],
    )
    assert set(_ASDL_JAVA_TYPE.keys()) == set(asdl.builtin_types)

    def __init__(self, context: AsdlJavaContext):
        super().__init__()
        self.context = context

        # Map name in Python.asdl to Java type (primitive, class or enum)
        context.asdl_java_map.update(NamingVisitor._ASDL_JAVA_TYPE)

        # Translation helpers from CPython to Java (e.g. in actions):
        self.translations = CodeTranslationCache('types', 'exprs',
                                                 cache_file_suffix=".c_java_map")
        self.translations.add_map('functions', encoder=function_encoder, decoder=function_decoder)
        
        #self.translations.load(self.context.input_maps)
        self.type_map = self.translations.types
        self.expr_map = self.translations.exprs
        self.function_map = self.translations.functions

        # Currently defining this top-level ASDL type:
        self.current_asdl_type: asdl.Type = None

    def add_asdl_type(self, cls: JavaType):
        """Add ASDL type realised by given JavaType to table"""
        if (t:=self.current_asdl_type):
            t.java_type = cls
            self.context.asdl_java_map[t.name] = cls
            self.current_asdl_type = None

    # def add_type(self, c_name: str, java_name: str):
    #     self.type_map[c_name] = java_name

    # def add_expr(self, c_expr: str, java_expr: str):
    #     self.expr_map[c_expr] = java_expr

    # def add_function(self, c_name: str, c_args: dict[str, str], java_name: str, java_args: dict[str, str]):
    #     self.function_map[c_name] = (c_args, java_name, java_args)

    def visitModule(self, mod):
        for dfn in mod.dfns:
            self.visit(dfn)

    def visitType(self, type: asdl.Type):
        # An ASDL Type is one top-level definition that may be a Sum
        # or Product, which will decide the Java class for t.
        self.current_asdl_type = type
        self.visit(type.value)

    def visitSum(self, sum: asdl.Sum):
        # An ASDL Sum defines t by |-separated parts
        sum.is_simple = is_simple(sum)
        name = self.current_asdl_type.name
        base = self.context.base_type
        if sum.is_simple:
            # The parts have no arguments, so the sum is represented
            # by an enum and the "Constructors" are constants.
            java_name = to_java_name(name, prefix='_', start_with_upper=True)
            cls = JavaPseudoEnum(java_name, PUBLIC, base)
        else:
            # The sum is represented by an abstract class.
            java_name = to_java_name(name, prefix='AST', start_with_upper=True)
            cls = JavaClass(java_name, ('public', 'abstract'), base)

        self.context.ast_package.add(cls)
        self.add_asdl_type(cls)
        # No need to visit the constructors

    def visitProduct(self, product: asdl.Product):
        # An ASDL Product defines t by a sequence of fields
        # A product is represented by a concrete (non-nested) class
        name = self.current_asdl_type.name
        java_name = to_java_name(name, start_with_upper=True)
        cls = JavaClass(java_name, PUBLIC)
        self.context.ast_package.add(cls)
        self.add_asdl_type(cls)
        # No need to visit the fields


class DefiningVisitor(asdl.VisitorBase):
    """
    Visitor to generate classes and enums for the AST.

    This relies on a mapping of the names of ASDL types to Java types,
    that has been stored in the context object by a NamingVisitor.
    """
    def __init__(self, context: AsdlJavaContext):
        super().__init__()
        self.context = context

        self.ast_package = context.ast_package

        self.default_visitor = JavaVisitorInterface("DefaultVisitor")
        self.ast_package.add(self.default_visitor)

        # Each non-simple sum type creates a base class for the class
        # created by each of its constructors, while the other node
        # classes extend the base_type. This stack remembers the
        # nesting sequence during the walk. (Only reaches 3 deep.)
        self.cls_stack: list[JavaClassOrInterface] = [context.base_type]

        # Currently defining this top-level ASDL type:
        self.current_asdl_type: asdl.Type = None

        # The default visitor interface is always under work. If a
        # companion interface exists for the current top-level ASDL
        # type, it is this one:
        self.current_visitor: JavaVisitorInterface = None

    @property
    def current_class(self):
        """The most recently begun Java class"""
        return self.cls_stack[-1]

    def begin_class_new(self, cls: JavaClass):
        """Push to AST classes stack used in the walk"""

        self.cls_stack.append(cls)

        # Add visit method to in progress visitor
        if (v:=self.current_visitor):
            v.add_visit_method(cls)

    def end_class(self):
        """Pop from class and visitor stacks used in the walk"""
        cls = self.cls_stack.pop()


    class ClassContext(AbstractContextManager):
        """A context manager to define self.current_class"""
        def __init__(self, outer: "DefiningVisitor", cls: JavaClassOrInterface):
            self.outer = outer
            self.cls = cls

        def __enter__(self) -> JavaClass:
            """Push to AST classes stack used in the walk"""
            outer = self.outer
            cls = self.cls
            outer.cls_stack.append(cls)
            # Add visit method to in progress visitor
            if (v:=outer.current_visitor):
                v.add_visit_method(cls)
            return cls

        def __exit__(self, exc_type, exc_value, traceback):
            """Pop from AST classes stack"""
            outer = self.outer
            assert outer.cls_stack
            cls = outer.cls_stack.pop()

    def ast_class(self, cls: JavaClass) -> "DefiningVisitor.ClassContext":
        """Make the given class the focus for definition
        
        Use this method as a context manager, within which scope the
        given class will be the self.current_class, and become the
        focus for adding members as we process ASDL fields and
        constructors. The previous current class will be restored on
        exit from the context.
        """
        return DefiningVisitor.ClassContext(self, cls)        


    class VisitorContext(AbstractContextManager):
        """A context manager to define self.current_visitor"""
        def __init__(self, outer: "DefiningVisitor"):
            self.outer = outer

        def __enter__(self):
            outer = self.outer

            assert isinstance(outer.current_asdl_type.value, asdl.Sum)
            assert not outer.current_asdl_type.value.is_simple
            assert outer.current_visitor is None

            # Create companion visitor for type (e.g. ASTExprVisitor)
            self.cls = outer.current_asdl_type.java_type
            iface = JavaVisitorInterface(self.cls.name + 'Visitor', PUBLIC)
            outer.ast_package.add(iface)

            outer.current_visitor = iface

            # The default visitor extends this interface too
            dv = outer.default_visitor
            dv.extends(iface)
            # ... and has a visit method specialised to cls
            dv.add(JavaMethod('visit', None, PUBLIC, args=[JavaVariable('node', self.cls)]))
            return iface

        def __exit__(self, exc_type, exc_value, traceback):
            outer = self.outer
            assert outer.current_asdl_type.java_type is self.cls
            outer.current_visitor = None

    def new_visitor(self):
        """Create a companion visitor for the current ASDL type
        
        Use this method as a context manager, within which scope a
        newly-created AST visitor will be the self.current_visitor,
        and become the focus for adding visit methods as we process
        ASDL constructors. The current top-level type has to be a Sum.
        The previous current visitor must be None, which will be the
        state again on exit from the context.
        """
        # TODO rethink current_visitor not None but default
        # ... so that visit methods are added there instead.
        return DefiningVisitor.VisitorContext(self)        

    def get_java_type(self, asdl_name: str, is_seq: bool = False) -> JavaType:
        """Map an ASDL type to its Java type
        
        This method consults a table of top-level and ASDL built-in
        types to find the Java type representing representing it.
        The type may be incomplete at this point. In the case of a
        sequence field, a type will be found or created by binding
        List<E> to the type representing elements.
        """
        if is_seq:
            element_type = self.get_java_type(asdl_name)
            return LIST.bind(element_type)
        return self.context.asdl_java_map[asdl_name]

    def visitModule(self, mod):
        for dfn in mod.dfns:
            self.visit(dfn)

    def visitType(self, type):
        self.current_asdl_type = type
        self.visit(type.value)

    def visitSum(self, sum: asdl.Sum):
        # Top level of ASDL, so type was created in naming pass
        with self.ast_class(self.current_asdl_type.java_type) as cls:
            if sum.is_simple:
                self.sum_as_enum(sum)
            else:
                self.sum_with_constructors(sum)

    def sum_as_enum(self, sum: asdl.Sum):
        cls = self.current_class
        assert isinstance(cls, JavaPseudoEnum)
        # The sum.types list names the enum constants.
        for t in sum.types:
            cls.add(t.name)

    def sum_with_constructors(self, sum: asdl.Sum):
        cls = self.current_class
        assert isinstance(cls, JavaClass)

        # Add the type's attributes to this base class
        for field in sum.attributes:
            type = self.get_java_type(field.type)
            init = default_value_for_java_type(type)
            cls.add(JavaField(field.name, type, PUBLIC, value=init))

        # Every non-simple sum creates a companion visitor.
        with self.new_visitor():
            # Declare a method for visting each sub-class
            for t in sum.types:
                self.visit(t)

    def visitConstructor(self, cons: asdl.Constructor):
        base = self.current_asdl_type.java_type
        java_name = to_java_name(cons.name)
        with self.ast_class(JavaClass(java_name, PUBLIC, base)) as cls:
            # TODO make cls a static nested class in base instead
            self.ast_package.add(cls)
            for field in cons.fields:
                self.visit(field)

    def visitField(self, field: asdl.Field):
        cls = self.current_class
        java_type = self.get_java_type(field.type)
        if field.seq:
            java_type = LIST.bind(java_type)            
            cls.imports.update([LIST, LIST_IMPL])
        cls.add(
            JavaField(field.name, java_type, PUBLIC, is_optional=field.opt))

    def visitProduct(self, product):
        # Top level of ASDL, so type was created in naming pass
        with self.ast_class(self.current_asdl_type.java_type) as cls:
            assert isinstance(cls, JavaClass)
            for field in product.fields:
                self.visit(field)
            for field in product.attributes:
                type = self.get_java_type(field.type)
                cls.add(JavaField(field.name, type, PUBLIC))


def main(context: AsdlJavaContext, input_file: str, dump_module=False):

    # Build an AST of the ASDL that describes the AST of the language.
    mod = asdl.parse(input_file)
    if dump_module:
        print('Parsed Module:')
        print(mod)
    if not asdl.check(mod):
        sys.exit(1)

    # Gather the names of data types and their translations to Java.
    # We do this before we encounter them as field types.
    names = NamingVisitor(context)
    names.translations.load(context.input_maps)
    names.visit(mod)

    # Write java_type_converter global dictionary with C-Java map.
    names.translations.save(context.output_maps)

    # Walk the tree defining the corresponding Java types.
    # These are the AST classes we use in the parser.
    definitions = DefiningVisitor(context)
    definitions.visit(mod)

    # Express the definitions as Java source.
    print("Writing output to", context.get_package_path())
    context.write_ast_package()


if __name__ == "__main__":
    prog_dir = Path(__file__).parent
    parser = ArgumentParser()
    parser.add_argument("input_file", type=Path, nargs='?',
                        default=Path(__file__).with_name('Python.asdl'),
                        help="ASDL defining the nodes (default: built-in Python.asdl)")
    parser.add_argument("output_dir", type=Path, nargs='?',
                        default=Path.cwd().joinpath(*OUTPUT_DIR.split('/')),
                        help=f"output directory for generated code (default: {OUTPUT_DIR})")
    parser.add_argument("-a", "--ast-package", default=AST_PACKAGE,
                        help=f"AST Java package name (default: {AST_PACKAGE})")
    parser.add_argument("-b", "--base-type",
                        default=BASE_TYPE,
                        help=f"Base class name in AST package (default: {BASE_TYPE})")
    parser.add_argument("-c", "--core-package",
                        default=CORE_PACKAGE,
                        help=f"Core Jython package name (default: {CORE_PACKAGE})")
    parser.add_argument("-m", "--input-maps", type=Path,
                        default=None,
                        help="Location of C-Java maps to read (default: same as input_file)")
    parser.add_argument("-d", "--dump-module", action="store_true")

    args = parser.parse_args()

    if args.input_maps is None and args.input_file.exists():
        args.input_maps = args.input_file.parent

    main(AsdlJavaContext(
        args.output_dir,
        args.core_package,
        args.ast_package,
        args.base_type,
        args.input_maps,
        args.output_dir,
        __file__
    ),
        args.input_file,
        args.dump_module)
