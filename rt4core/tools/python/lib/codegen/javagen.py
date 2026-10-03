"""
This module provides Python classes that can be used to describe Java
classes, and to generate the corresponding Java source code. The
classes here are based on the grammar of types declarations and method
definitions in The Java Language Specification SE 17 (JLS17). We make
simplifications and omissions, since we do not need all the concepts.

Additionally, there are specialised variants such as `JavaPseudoEnum`
to create a JavaClass that behaves almost like a Java-enum but extends
a base class. We also support memoized methods in two variants: a more
general version and a specialised version used in our generated parser.

Much of this code originated in Tobias Kohn's Java-pegen project. It
has been extensively adapted for use in Jython.
"""
from collections import namedtuple
from collections.abc import Set, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
import itertools
from pathlib import Path
from typing import Callable, Optional, TypeAlias
import re


# The list of default methods is used to determine whether a method needs an `@Override` annotation.
_JAVA_DEFAULT_METHODS = {
    'equals',
    'hashCode',
    'toString',
}

_JAVA_MODIFIERS = [
    'public', 'protected', 'private', 'abstract', 'static', 'final',
    'strictfp', 'transient', 'volatile'
]

_JAVA_KEYWORDS = {
    # Keywords
    'continue', 'for', 'new', 'switch',
    'assert', 'default', 'goto', 'package', 'synchronized',
    'do', 'if', 'private', 'this',
    'break', 'implements', 'throw',
    'else', 'import', 'throws',
    'case', 'enum', 'instanceof', 'return', 
    'catch', 'extends', 'try',
    'final', 'interface',
    'class', 'finally',
    'const', 'native', 'super', 'while', '_',
}

# We need a set of all reserved names in order to avoid Java keywords.
# Later we shall add names commonly appearing unqualified in the code:
# primitives and those from "java.lang" and "java.util".
_JAVA_RESERVED_NAMES = set(_JAVA_KEYWORDS) | set(_JAVA_MODIFIERS)

def reserved_name(name:str) -> bool:
    """Reserved names are keywords, primitives, or in java.lang"""
    return name in _JAVA_RESERVED_NAMES

def resolve_name(given: "Optional[str|JavaType]") -> "JavaType":
    """Resolve a name to a type in primitives or standard packages
    
    Most times we hope to receive a JavaType, but sometimes it is
    convenient to supply a string, meaning a primitive or a type from
    java.lang or java.util, or None meaning void.
    """
    if given is None:
        return VOID
    elif isinstance(given, JavaType):
        return given
    elif isinstance(given, str):
        if (type := JAVA_PRIMITIVES.get(given)):
            return type.primitive
        else:
            for pkg in (JavaPackage.JAVA_LANG, JavaPackage.JAVA_UTIL):
                if (type := pkg.get(given)):
                    return type
    raise ValueError(f"unable to resolve {given!r} to a standard Java type")


def checked_java_name(name: str) -> str:
    """Return the name argument if a valid Java name.
    
    If not, we shall raise a ValueError (or TypeError).
    """
    def disallow_in(pkg_name: str):
        """Look for name in JavaPackage.pkg_name"""
        # During module initialisations attribute may be missing.
        pkg = getattr(JavaPackage, pkg_name, None)
        if pkg is not None and pkg.get(name) is not None:
            raise ValueError(f"Name {name} clashes with {pkg.name} member")

    if not isinstance(name, str):
        raise TypeError("name must be a string")
    allowed = re.compile(r"[a-zA-Z_$][a-zA-Z_0-9$<,>]*")
    if not (allowed.fullmatch(name)):
        raise ValueError(f"A Java name contains only letters, digits and '_' ('{name}')")

    if reserved_name(name):
        # Diagnose name clashes with pre-defined packages.
        disallow_in("JAVA_LANG")
        disallow_in("JAVA_UTIL")
        raise ValueError(f"The name cannot be a keyword or primitive")

    return name


class JavaModifiers(set):
    """A set of modifiers (public, )"""

    # At most one allowed:
    _PPP = {'public', 'protected', 'private'}

    def __str__(self):
        ordered = [m for m in self._ORDER if m in self]
        return ' '.join(ordered)

    @classmethod
    def allowable(cls, modifier:str) -> bool:
        """Test a single string is allowable modifier"""
        return modifier in cls.ALL

    @classmethod
    def valid(cls, modifiers:Iterable[str]) -> bool:
        """Test every string in iterable is allowable modifier"""
        return cls.ALL.issuperset(modifiers)

    @classmethod
    def invalid_set(cls, modifiers:Iterable[str]) -> set[str]:
        """Return disallowed modifiers"""
        return set(modifiers) - cls.ALL

    @classmethod
    def _check(cls, s: set[str]) -> None:
        """Raise ValueError if the contents of s are not valid"""
        invalid = s - cls.ALL
        if invalid:
            raise ValueError(f"Invalid modifier(s) {invalid}")
        if len(s.intersection(JavaModifiers._PPP)) > 1:
            raise ValueError(f"At most one of {JavaModifiers._PPP} allowed")

    def add(self, other):
        super().add(other)
        self._check(self)

# Shorthands for modifier specifications
PUBLIC = ('public',)
PUBLIC_FINAL = ('public', 'final')
PUBLIC_STATIC = ('public', 'static')


class JavaClassModifiers(JavaModifiers):
    """A set of modifiers (public, abstract, etc)"""
    _ORDER = [
        'public', 'protected', 'private', 
        'abstract', 'static', 'final',
        'sealed', 'non-sealed', 'strictfp'
    ]
    ALL = frozenset(_ORDER)

    def __init__(self, modifiers:Iterable[str]=()):
        super().__init__(modifiers)
        self._check(self)


class JavaMethodModifiers(JavaModifiers):
    """A set of modifiers (public, synchronized, etc)"""
    _ORDER = [
        'public', 'protected', 'private',
        'abstract', 'static', 'final',
        'synchronized', 'native', 'strictfp'
    ]
    ALL = frozenset(_ORDER)

    def __init__(self, modifiers:Iterable[str]=()):
        super().__init__(modifiers)
        self._check(self)


class JavaFieldModifiers(JavaModifiers):
    """A set of modifiers (public, volatile, etc.)"""
    _ORDER = [
        'public', 'protected', 'private',
        'static', 'final',
        'transient', 'volatile'
    ]
    ALL = frozenset(_ORDER)

    def __init__(self, modifiers:Iterable[str]=()):
        super().__init__(modifiers)
        self._check(self)


class JavaModifiersMixin:
    """A mix-in class providing (generic) JavaModifiers
    
    A Python class that mixes in a JavaModifiersMixin must have a
    `self.modifiers` of a specific type. The mix-in adds boolean
    properties of the form `is_<MMM>` that determine whether the
    modifiers include the modifier `<MMM>`.
    """
    @property
    def is_public(self) -> bool:
        return 'public' in self.modifiers

    @property
    def is_protected(self) -> bool:
        return 'protected' in self.modifiers

    @property
    def is_private(self) -> bool:
        return 'private' in self.modifiers

    @property
    def is_static(self) -> bool:
        return 'static' in self.modifiers

    @property
    def is_final(self) -> bool:
        return 'final' in self.modifiers


class JavaType:
    """
    Any Java type (class, interface, enum, etc.). Variables,
    parameters, fields etc. have types, although since they are
    often supplied as strings in this code, we also have a
    package lookup to map strings to types.

    name            -- of the type
    modifiers       -- Java class modifiers
    default_value   -- of variable of this type
    comment         -- to appear in source
    parent          -- containing class, package or None
    """
    def __init__(
            self,
            name: str,
            default_value: str,
            *,
            parent: "Optional[JavaClassOrInterface|JavaPackage]" = None,
    ):
        self.name = checked_java_name(name)
        self._parent = parent
        if isinstance(parent, JavaClassOrInterface):
            parent.nested[name] = self
        if default_value != "null":
            self._default_value = default_value

    def __repr__(self):
        return f"{self.__class__.__name__}({self.name!r})"

    def __str__(self):
        # In an f-string {type} should mean type.name as a string
        return self.name

    def __hash__(self):
        return hash(self.qualname)

    def __eq__(self, other):
        return self is other

    @property
    def qualname(self)->str:
        """Qualified (dotted) Java name of class/interface"""
        if (p := self._parent) is None or (p is JavaPackage.JAVA_LANG):
            return self.name
        else:
            return '.'.join([self._parent.qualname, self.name])

    @property
    def package(self) -> "JavaPackage|None":
        """Package containing this type"""
        current = self
        while isinstance(p:=current._parent, JavaType):
            current = p
        return p

    @property
    def parent(self) -> "JavaClassOrInterface|None":
        """Type within which this type is nested (or None)"""
        p = self._parent
        return p if isinstance(p, JavaType) else None

    @property
    def is_primitive(self) -> bool:
        """Type is primitive (in no package)"""
        return self._parent is None

    @property
    def default_value(self) -> str:
        """Default value of a variable of this type"""
        return self._default_value if self.is_primitive else "null"


class JavaReferenceType(JavaType):
    """A class, interface, type variable or array type.
    
    This is essentially to specify the type is not primitive. The main
    reason to introduce this class is to represent type parameters
    distinctly from classes/interfaces.
    """
    def __init__(
            self,
            name: str,
            parent: "Optional[JavaClassOrInterface|JavaPackage]" = None,
        ):
        super().__init__(name, "null", parent=parent)


class JavaTypeParameter(JavaReferenceType):
    """
    A Java type parameter introduces and bounds a type variable
    
    Its name is a variable used as a type in class, interface, method,
    and constructor bodies, and are declared in the type parameter list
    of a generic class or interface, method or constructor. We may supply
    them when we create a JavaClass or JavaInterface.
    """
    def __init__(self, name: str, base: "Optional[JavaClass]" = None,
            additional_bounds: Iterable["JavaInterface"] = ()):
        super().__init__(name, parent=None)
        self.base: JavaClass = OBJECT if base is None else base
        self.additional_bounds = set(additional_bounds)

    def __repr__(self):
        return f"{self.__class__.__name__}({self.name!r})"

    def __str__(self):
        return self.name

    def extends(self, base: "JavaClass"):
        assert isinstance(base, JavaClass)
        self.base = base
        return self

    def bound(self, iface: "JavaInterface"):
        assert isinstance(iface, JavaInterface)
        self.additional_bounds.add(iface)
        return self

    @property
    def declaration(self) -> str:
        """Return the declaration of this type parameter"""
        bounds = list(self.additional_bounds)
        if self.base is not OBJECT:
            bounds.insert(0, self.base)
        if bounds:
            return f"{self.name} extends {' & '.join(str(b) for b in bounds)}"
        else:
            return self.name


class JavaClassOrInterface(JavaReferenceType, JavaModifiersMixin):
    """
    Common properties of classes and interfaces.

    name        -- of the type
    modifiers   -- Java class modifiers
    comment     -- to appear in source
    parent      -- containing class or interface
    generics    -- parameterising the type
    """
    def __init__(
            self,
            name: str,
            modifiers: Iterable[str],
            *,
            comment: Optional[str] = None,
            parent: "Optional[JavaClassOrInterface]" = None,
            generics: Iterable[JavaTypeParameter|str] = (),
    ):
        assert parent is None or isinstance(parent, JavaClassOrInterface)
        super().__init__(name, parent)

        self.modifiers = JavaClassModifiers(modifiers)
        self.comment = comment

        # TODO make fields and methods dict
        self.fields: list[JavaField] = []
        self.methods: list[JavaMethod] = []
        self.nested: dict[str, JavaClassOrInterface] = {}

        def param(g: str| JavaTypeParameter) -> JavaTypeParameter:
            return g if isinstance(g, JavaTypeParameter) else JavaTypeParameter(g)

        self.generics = {g:param(g) for g in generics}

        # bindings map a particular assignment of type parameters to
        # a specialisation of this generic type, forming a cache.
        self.bindings: dict[tuple, JavaClassOrInterface] = \
            dict() if self.generics else None

        self.imports: Set[str] = set()
        self.expose_fields: Optional[str] = None

    @property
    def is_interface(self):
        return isinstance(self, JavaInterface)

    def bind(self, *types: "Iterable[JavaClassOrInterface]"):

        # Make types into a key we can use in self.bindings
        if not isinstance(types, tuple):
            types = tuple(types)

        if not all(isinstance(t, JavaClassOrInterface) for t in types):
            raise TypeError("Bound values must be classes/interfaces")
        if len(self.generics) != len(types):
            raise ValueError(f"Number of types {len(types)} does not match generic {self.generics}")

        if (existing:=self.bindings.get(types)) is not None:
            # We have we seen this one before
            return existing
        else:
            # Make up a name for the bound class
            name = f"{self.name}<{','.join(t.name for t in types)}>"

            if self.is_interface:
                cls = JavaInterface(name, self.modifiers)
            else:
                cls = JavaClass(name, self.modifiers)
            self.bindings[types] = cls

        return cls


class JavaPackage:
    """A named namespace in which top-level types are defined.
    
    A package in Java is not much more than a dotted name.
    It may contain (top-level) declarations of classes and
    interfaces (see JLS 17 7.3, 7.6).
    """
    def __init__(self, name: str, types:Iterable[JavaClassOrInterface]=()):
        """Create a package and optionally add types.

        name : of the package to create.
        types : an iterable of types to add.
        """
        if not isinstance(name, str):
            raise TypeError(f"Package name must be a string, not {name!r}.")

        self.name = name
        self.types: dict[str, JavaClassOrInterface] = {}
        for t in types:
            self.add(t)

    @property
    def qualname(self)->str:
        """Qualified (dotted) Java name of package"""
        return self.name

    def __str__(self):
        return self.name

    def __repr__(self):
        return f"JavaPackage('{self.name}')"

    def __hash__(self):
        return hash(self.name)

    def __eq__(self, other):
        return self is other

    def __getitem__(self, key) -> JavaClassOrInterface:
        return self.types[key]

    def __setitem__(self, key, value) -> None:
        if (existing:= self.types.get(key)) is None:
            self.types[key] = value
        elif existing is not value:
            raise KeyError(f"{key} is already defined in {self.name}")

    def __contains__(self, item:str):
        return item in self.types

    def add(self, type: JavaClassOrInterface):
        """Add the type to this namespace
        
        type (JavaType): to add must not be a nested type or already
            in another package.
        """
        name = type.name

        if (p:=type.package) is not self:
            if p is None:
                type._parent = self
            else:
                # p is some other package or a class with no package
                raise KeyError(f"Type {name} is already in {p!r}")

        # type points at this package. Point back.
        self[name] = type

        return type

    def add_all(self, types: Iterable[JavaClassOrInterface]):
        for t in types:
            self.add(t)

    def get(self, name: str) -> JavaClassOrInterface | None:
        """Return type by this name or None if not in namespace"""
        return self.types.get(name)


class JavaContext:
    """A context object for Java code generation
    
    We group together here some configuration information for a round
    of code generation, and the set of packages into which we generate
    class definitions, or that contain pre-existing data types we refer
    to from our own code (like primitives, the types in java.lang or
    our own core classes).

    Packages contain top-level types (classes, interfaces and enums)
    for which we eventually write source files (if not pre-existing).
    Top-level types may define nested types in their generated source
    file.
    
    As generation proceeds, the entire description of the code,
    and related configuration (like line width) is attached to the
    current JavaContext object. This saves us from creating mutable
    data at module global level and accessible outside our control to
    from modules.
    """
    def __init__(self):
        self.packages = {}

        # Standard packages
        self.add_package(JavaPackage.JAVA_LANG)
        #self.add_package(JavaPackage.JAVA_UTIL)

    def add_package(self, package: JavaPackage) -> JavaPackage:
        """Register a package in the context.
        
        Multiple registrations of the same package are allowed,
        but redefinition of the same name is an error.
        """
        name = package.name
        p = self.packages.get(name)
        if p is None:
            self.packages[name] = package
        elif p is not package:
            raise ValueError(f"a different package is already called {name}")
        return package

    def get_package(self, name:str) -> JavaPackage|None:
        """Retrieve a package by name (or None if not found)"""
        return self.packages.get(name)


class JavaDeclarable:
    """
    Any (supported) entity that would need declaration.

    This is a base class that contains the properties, checks and
    accessors common to classes, members, local variables, etc. for
    which we need to generate code.
    """
    def __init__(
            self,
            name: str,
            type: JavaType | str | None,
            *,
            comment: Optional[str] = None
    ):
        self.name = checked_java_name(name)
        self.type = resolve_name(type)
        self.comment = comment

    def __repr__(self):
        return f"{self.__class__.__name__}({self.name!r}, {self.type!r})"

    def get_comment(self) -> str:
        """
        Returns the comment associated with this object or the empty string.
        """
        if comment := self.comment:
            comment = comment.strip()
            if comment[0] == '/':
                return f"  {comment}\n"
            elif '\n' in comment:
                return '  /* ' + comment.replace('\n', '\n   * ') + '\n   */\n'
            else:
                return '  // ' + comment + '\n'
        else:
            return ''


class JavaMember(JavaDeclarable, JavaModifiersMixin):
    """
    A member of a class, meaning a field, method or nested class.
    Members have attributes relating to visibility and staticness.
    """
    def __init__(
            self,
            name: str,
            type: JavaType | str | None,
            modifiers: JavaModifiers,
            *,
            comment: Optional[str] = None,
    ):
        super().__init__(name, type, comment=comment)
        self.modifiers = modifiers

    @property
    def declaration(self) -> str:
        """
        Returns a declaration for this field.
        """
        c = self.get_comment()
        m = str(self.modifiers)
        return f"{c}  {m!s} {self.type} {self.name};"


class JavaField(JavaMember):
    """
    A field member of a class. Fields are class members
    that must be given a value if they are final.
    """
    def __init__(
            self,
            name: str,
            type: JavaType | str,
            modifiers: Iterable[str] = (),
            *,
            value: Optional[str] = None,
            comment: Optional[str] = None,
            # TODO Not Java. Consider managing at ASDL level.
            is_exposed: bool = False,
            is_optional: bool = False
    ):
        super().__init__(name, type, JavaFieldModifiers(modifiers), comment=comment)

        self.init_value = value

        # TODO is this code for "public" or a distinct idea?
        # Getters are created if not private and *not* exposed. (Odd.)
        self.is_exposed = is_exposed

        # TODO consider managing in client since not a Java concept
        # This reflects use of ? in the ASDL. Type must be a reference (I think).
        self.is_optional = is_optional

    def __str__(self):
        return f"{self.type} {self.name}"

    @property
    def declaration(self) -> str:
        """
        Returns a declaration for this field.
        """
        decl = ' '.join(s for s in (str(self.modifiers), self.type.name, self.name) if s)
        init = " = " + self.init_value if self.init_value else ''
        return f"{self.get_comment()}  {decl}{init};"

    @property
    def forced_init_value(self):
        if not self.init_value:
            return default_value_for_java_type(self.type)
        else:
            return self.init_value

    def interface_declarations(self) -> Optional[str]:
        """
        Returns the getter and/or setter for this field if it is public and non-static.  Otherwise, returns `None`.
        """
        if not self.is_static and not self.is_private:
            decls = f"  {self.type} get{self.title_name}();\n"
            if not self.is_readonly:
                # TODO Shouldn't this be a JavaMethod?
                decls += f"\n  void set{self.title_name}({self.type} {self.name});\n"
            return decls
        else:
            return None

    @property
    def getter(self) -> str:
        """
        Returns a getter method for this field.
        """
        # TODO Shouldn't this be a JavaMethod?
        s = ' static' if self.is_static else ''
        return f"  public{s} {self.type} get{self.title_name}() {{\n    return this.{self.name};\n  }}"

    @property
    def is_optional(self) -> bool:
        """
        A variable with an initialisation value is considered 'optional' in the sense that we do not necessarily
        need to provide a value for it as an argument, say.
        """
        # TODO Surely related to self.is_optional, but isn't.
        return self.init_value is not None

    @is_optional.setter
    def is_optional(self, value: bool):
        """
        If you set a variable to be optional, it receives the default initialisation value unless there already is
        an initialisation value present (in that case, it would not be overwritten).
        """
        if value:
            if self.init_value is None:
                self.init_value = default_value_for_java_type(self.type)
        else:
            self.init_value = None

    @property
    def is_readonly(self) -> bool:
        return self.is_final

    @is_readonly.setter
    def is_readonly(self, value: bool):
        self.is_final = value

    @property
    def param_decl(self) -> str:
        """
        Returns a parameter declaration, i.e. without the initialisation (if there is any).
        """
        return f"{self.type} {self.name}"

    @property
    def setter(self) -> str:
        """
        Returns a setter method for this field.
        """
        s = ' static' if self.is_static else ''
        n = self.name
        return f"  public{s} void set{self.title_name}({self.type} {n}) {{\n    this.{n} = {n};\n  }}"

    @property
    def title_name(self) -> str:
        """
        Returns the name with a capital first letter.  Used for creating getter and setter methods.
        """
        return self.name.title().replace('_', '')


class JavaVariable(JavaDeclarable):
    """
    A Java variable is a local variable or a method parameter.
    """
    def __init__(
            self,
            name: str,
            type: str,
            init_value: Optional[str] = None,
            *,
            comment: Optional[str] = None,
            is_final: bool = False,
    ):
        super().__init__(name, type, comment=comment)
        self.init_value = init_value
        self.is_final = is_final

        # TODO remove this by making it a client issue
        # Currently used to decide how many Java constructors to generate.
        # Better to let the client decide and declare them separately.
        self.is_optional = False

    @staticmethod
    def fromField(field:JavaField) -> "JavaVariable":
        """Declare a variable (method parameter) named after a field"""
        # TODO reverse the logic so a field may have a looser type?
        var = JavaVariable(field.name, field.type)
        var.is_optional = field.is_optional
        return var

    def __str__(self):
        if self.init_value:
            return f"{self.type} {self.name} = {self.init_value}"
        else:
            return f"{self.type} {self.name}"

    @property
    def declaration(self) -> str:
        """
        Returns a declaration for this variable.
        """
        f = ' final' if self.is_final else ''
        return f"{self.get_comment()}  {f} {str(self)};"

    @property
    def forced_init_value(self):
        if not self.init_value:
            return default_value_for_java_type(self.type)
        else:
            return self.init_value

    @property
    def is_readonly(self) -> bool:
        return self.is_final

    @is_readonly.setter
    def is_readonly(self, value: bool):
        self.is_final = value

    @property
    def param_decl(self) -> str:
        """
        Returns a parameter declaration, i.e. without the initialisation (if there is any).
        """
        return f"{self.type.name} {self.name}"


class JavaMethod(JavaMember):
    """
    Represents a Java method (or constructor by extension).
    """
    def __init__(
            self,
            name: str,
            return_type: Optional[JavaType|str] = None,
            modifiers: Iterable[str] = (),
            args: Optional[JavaVariable|list[JavaVariable]] = None,
            body: Optional[str|list[str]|Callable] = None,
            *,
            comment: Optional[str] = None,
            generics: Optional[list[str]|str] = None,

            is_override: Optional[bool] = None
    ):
        super().__init__(name, return_type, JavaMethodModifiers(modifiers), comment=comment)

        if isinstance(generics, str):
            generics = generics.split(',')
        self.generics = generics
        self.modifiers = JavaMethodModifiers(modifiers)

        if args is None:
            args = []
        elif isinstance(args, str):
            args = [args]
        elif not isinstance(args, Iterable):
            args = [args]
        self.args = args

        self.body = [ body ] if isinstance(body, str) else body
        if is_override is None:
            is_override = name in _JAVA_DEFAULT_METHODS
        self.is_override = is_override

    def __str__(self):
        return self._get_head() + ';'

    def add(self, item):
        """
        Adds either a variable or a line of code to the body of the method.
        """
        if isinstance(item, JavaVariable):
            if isinstance(self.args, list):
                self.args.append(item)
            else:
                self.args = [item]
        elif isinstance(item, str) or hasattr(item, 'generate_code'):
            if isinstance(self.body, list):
                self.body.append(item)
            elif isinstance(self.body, str):
                self.body = [self.body, item]
            else:
                self.body = [item]
        elif isinstance(item, (list, set, tuple)):
            for i in item:
                self.add(i)
        else:
            raise ValueError(f"cannot add item to Java method: '{item}'")

    def _get_head(self) -> str:
        p = 'public ' if self.is_public else 'private '
        s = 'static ' if self.is_static else ''
        generics = f"<{','.join(self.generics)}> " if self.generics else ''
        return f"{p}{s}{generics}{self.type} {self.name}({self._get_args()})"

    def _get_iface_head(self, n: int) -> str:
        generics = f"<{','.join(self.generics)}> " if self.generics else ''
        return f"{generics}{self.type} {self.name}({self._get_args(n)});"

    def _get_body(self) -> str:
        if isinstance(self.body, (list, tuple)):
            body = [
                item.generate_code() if hasattr(item, 'generate_code') else item for item in self.body
            ]
            return '    ' + '\n    '.join(body)
        elif isinstance(self.body, str):
            return '    ' + self.body
        elif callable(self.body):
            return self.body()
        else:
            return ''

    def _get_args(self, n: Optional[int] = None) -> str:
        """
        Returns the list of arguments where `n` specifies the number of maximum number of arguments to include.  This
        allows you to easily get the argument lists for overloaded variants.
        """
        if self.all_args:
            if isinstance(n, int) and 0 <= n <= len(self.all_args):
                return ', '.join(a.param_decl for a in self.all_args[:n])
            else:
                return ', '.join(a.param_decl for a in self.all_args)
        else:
            return ''

    @property
    def all_args(self) -> list[JavaVariable]:
        """
        Returns all arguments.
        """
        return self.args

    @property
    def declaration(self) -> str:
        """
        Returns the full declaration of the function or method.
        """
        o = '@Override\n  ' if self.is_override and not self.is_constructor else ''
        return f"{self.get_comment()}  {o}{self._get_head()} {{\n{self._get_body()}\n  }}"

    def get_all_declarations(self) -> str:
        # TODO Don't deal with overloading like this.
        """
        If some arguments are optional, this will create a number of different method declarations/implementations.
        Otherwise, the result will be the same as from `declaration`.

        Note: this method is not a property to make it more explicit that a number of different method declarations
        are created.
        """
        # Count the number of optional arguments (fields declared with ? in ADSL)
        n_opt = sum(a.is_optional for a in self.all_args)
        # We create a supplementary constructor for each
        if n_opt > 0:
            p = 'public ' if self.is_public else 'private'
            s = 'static ' if self.is_static else ''
            o = '@Override\n  ' if self.is_override else ''
            generics = f"<{','.join(self.generics)}> " if self.generics else ''
            head = f"{o}{p}{s}{generics}{self.type} {self.name}"
            ret = ('return ' if self.type != 'void' else '') + self.name

            decls = [ self.declaration ]

            for i in range(n_opt):
                params = []
                args = []
                j = i
                for a in self.all_args:
                    if a.is_optional:
                        j -= 1
                        if j < 0:
                            args.append(default_value_for_java_type(a.type))
                            continue
                    params.append(a.param_decl)
                    args.append(a.name)
                decls.append(
                    f"  {head}({', '.join(params)}) {{\n    {ret}({', '.join(args)});\n  }}"
                )

            return '\n\n'.join(decls)

        return self.declaration

    def interface_declarations(self) -> Optional[str]:
        """
        Returns all the overloaded variants of this method,
        but without body or private/public marker for
        interface declarations.
        """
        if self.is_public and not self.is_static:
            decls = []
            mandatory_arg_count = len([a for a in self.args if not a.is_optional])
            n = len(self.args)
            while n >= mandatory_arg_count:
                decls.append(self._get_iface_head(n))
                n -= 1
            return '  ' + '\n  '.join(decls) + '\n'
        else:
            return None

    @property
    def is_constructor(self) -> bool:
        return isinstance(self, JavaConstructor)


class JavaConstructor(JavaMethod):
    """
    Represents a Java constructor.

    In support of the ADSL constructor argument syntax "?", meaning
    the field is optional, we support the generation in
    get_all_declarations() of multiple constructors omitting
    successively more of the optional arguments. This does not create
    all the possibilities you might find useful, although they are
    necessarily unique.
    """

    def __init__(
            self,
            cls: 'JavaClass',
            modifiers: Iterable[str] = (),
            args: Optional[JavaVariable|list[JavaVariable]] = None,
            body: Optional[str|list[str]|Callable] = None,
            *,
            comment: Optional[str] = None,
            generics: Optional[list[str]|str] = None
    ):
        super().__init__(cls.name, cls, modifiers, args, body,
                         comment=comment, generics=generics,
                         is_override=False)
        self.cls = cls

    def __repr__(self):
        return f"{self.__class__.__name__}({self.cls!r}, {self.name!r}, {self.type!r})"

    def __str__(self):
        return self._get_head() + ';'

    def _get_head(self) -> str:
        p = 'public ' if self.is_public else 'private '
        return f"{p}{self.name}({self._get_args()})"

    def _get_iface_head(self, n: int) -> str:
        assert False # TODO never in a constructor
        generics = f"<{','.join(self.generics)}> " if self.generics else ''
        return f"{generics}{self.type} {self.name}({self._get_args(n)});"

    def _get_body(self) -> str:
        if isinstance(self.body, (list, tuple)):
            body = [
                item.generate_code() if hasattr(item, 'generate_code') else item for item in self.body
            ]
            return '    ' + '\n    '.join(body)
        elif isinstance(self.body, str):
            return '    ' + self.body
        elif self.body is None:
            # Automatically create a body for the constructor
            code = []
            if self.cls.has_base_class:
                base_fields = self.cls.base_fields
                super_args = ', '.join(a.name for a in base_fields)
                code.append(f"super({super_args});")
            for a in self.args:
                code.append(f"this.{a.name} = {a.name};")
            return '    ' + '\n    '.join(code)
        elif callable(self.body):
            return self.body()
        else:
            return ''

    @property
    def all_args(self) -> list[JavaVariable]:
        """
        Returns all the arguments of this constructor definition, and
        those for the base class.
        """
        # TODO the logic seems ASDL-specific so belongs up a layer
        if self.cls.has_base_class:
            return self.args + [f for f in self.cls.base_fields]
        else:
            return self.args

    def get_all_declarations(self) -> str:
        # TODO Don't deal with overloading like this.
        """
        If some arguments are optional, this will create a number of
        differently long method declarations/implementations.
        Otherwise, the result will be the same as from `declaration`.

        Note: this method is not a property to make it more explicit
        that a number of different method declarations are created.
        """
        # Count the number of optional arguments (fields declared with ? in ADSL)
        n_opt = sum(a.is_optional for a in self.all_args)
        # We create a supplementary constructor for each
        if n_opt > 0:
            p = 'public ' if self.is_public else 'private'
            s = 'static ' if self.is_static else ''
            head = f"{p}{s}{self.name}"
            ret = 'this'

            decls = [ self.declaration ]

            for i in range(n_opt):
                params = []
                args = []
                j = i
                for a in self.all_args:
                    if a.is_optional:
                        j -= 1
                        if j < 0:
                            args.append(default_value_for_java_type(a.type))
                            continue
                    params.append(a.param_decl)
                    args.append(a.name)
                decls.append(
                    f"  {head}({', '.join(params)}) {{\n    {ret}({', '.join(args)});\n  }}"
                )

            return '\n\n'.join(decls)

        return self.declaration

    def interface_declarations(self) -> Optional[str]:
        """
        Constructors do not appear in an interface declarations.
        """
        return None


class JavaClass(JavaClassOrInterface):
    """
    Represents a Java class and allows you to write the class to file.
    """

    def __init__(
            self,
            name: str,
            modifiers: Iterable[str] = (),
            base: "Optional[JavaClass]" = None,
            *,
            comment: Optional[str] = None,
            generics: list[str] = (),
            visitable: bool = True,
    ):
        super().__init__(name, modifiers, comment=comment, generics=generics)

        self.base: JavaClass|None = base            # extends
        self._implements: Set[JavaInterface] = set() # implements

        self.constructor = JavaConstructor(self, ('public',))

        self.visitable: bool = visitable
        self.expose_fields: Optional[str] = None  

    def extends(self, base: "JavaClass"):
        assert isinstance(base, JavaClass)
        self.base = base
        return self

    def implements(self, iface: "JavaInterface"):
        assert isinstance(iface, JavaInterface)
        self._implements.add(iface)
        return self

    def add(self, item: JavaMember | JavaClassOrInterface | Iterable):
        """
        Add a method, field or nested class or interface.

        This method adds one or more items to the body of this class.
        It is polymorphic in that the action is determined by the type
        of the item supplied. It will also accept an iterable of items,
        interpreting this as a request to add each successively.

        add() never means add to the inheritance hierarchy: use extends()
        and implements() for that.
        """
        if isinstance(item, JavaMethod):
            # TODO can't use a dict (unless hash suitably defined)
            self.methods.append(item)
        elif isinstance(item, JavaField):
            # TODO use a dict
            i_name = item.name
            if any(f.name == i_name for f in self.fields):
                raise KeyError(f"field '{i_name}' already defined in class '{self.name}'")
            self.fields.append(item)
            # TODO consider deducing arg lists at ASDL level instead
            self.constructor.add(JavaVariable.fromField(item))
        elif isinstance(item, JavaClassOrInterface):
            self.nested[item.name] = item
        elif isinstance(item, Iterable):
            for i in item:
                self.add(i)
        else:
            raise ValueError(f"cannot add {item!r} to Java class")

    def add_field(self, name: str, type: str) -> JavaField:
        var = JavaField(name, type)
        self.add(var)
        return var

    def add_method(self, name: str, return_type: Optional[JavaType|str] = None) -> JavaMethod:
        method = JavaMethod(name, return_type, PUBLIC)
        self.add(method)
        return method

    def _create_expose_fields_method(self) -> Optional[str]:
        """
        Returns either `None` or the code of a method that returns a list with the names of all fields, depending
        on the flag `self.expose_fields`.
        """
        if self.expose_fields and self.fields:
            name = self.expose_fields() if callable(self.expose_fields) else str(self.expose_fields)
            fields = [ f.name for f in self.fields ]
            return f"  public String[] {name}() {{\n    return new String[] {{ {', '.join(fields)} }}\n  }}"
        else:
            return None

    @property
    def all_fields(self) -> list[JavaField]:
        """
        Returns a (possibly empty) list of all fields, including those of base classes.
        """
        if isinstance(self.base, JavaClass):
            return self.fields + self.base.all_fields
        else:
            return self.fields

    @property
    def base_fields(self) -> list[JavaField]:
        """
        Returns a (possibly empty) list of all fields defined in the base class.
        """
        if isinstance(self.base, JavaClass):
            return self.base.all_fields
        else:
            return []

    @property
    def declaration(self) -> str:
        if isinstance(self.base, JavaClass):
            extends_decl = ' extends ' + self.base.name
        elif self.base:
            extends_decl = ' extends ' + str(self.base)
        else:
            extends_decl = ''
        if self._implements:
            implements_decl = ' implements ' + ', '.join(i.name for i in self._implements)
        else:
            implements_decl = ''
        code = []
        if self.package:
            code.append(f"package {self.package};\n")
        if self.imports:
            for t in sorted(self.imports, key=lambda x: x.qualname):
                code.append(f"import {t.qualname};")
            code.append('')
        prefix = (' '.join(m for m in _JAVA_MODIFIERS if m in self.modifiers) + ' ') if self.modifiers else ''
        generics = f"<{', '.join(map(str, self.generics.values()))}>" if self.generics else ''
        code.append(f"{self.get_comment()}{prefix}class {self.name}{generics}{extends_decl}{implements_decl} {{")
        # Add fields
        for field in self.fields:
            code.append(field.declaration)
        code.append('')
        # If there are values to be included, get them (see `JavaPseudoEnum` below)
        gv = getattr(self, '_get_values', None)
        if gv and (value_decls := gv()):
            code.append(value_decls)
            code.append('')
        # Add any nested classes (if there are any)
        if self.nested:
            code.append('')
            for cls in self.nested.values():
                decl = cls.declaration.replace('\n', '\n  ')
                code.append('  ' + decl)
                code.append('')
        # Add constructors if there are any fields (even by inheritance).
        if self.all_fields:
            code.append(self.constructor.get_all_declarations())
            code.append('')
        # Add getters and setters
        for field in self.fields:
            if not field.is_private and not field.is_exposed:
                code.append(field.getter)
                if not field.is_readonly:
                    code.append(field.setter)
        # Add methods
        for method in self.methods:
            code.append(method.get_all_declarations())
        # If the field names should we exposed by a specific method, we do that, too
        ef = self._create_expose_fields_method()
        if ef is not None:
            code.append(ef)
        code.append('}')
        return '\n'.join(code)

    def get_comment(self) -> str:
        """
        Returns the comment associated with this object or the empty string.
        """
        if comment := self.comment:
            comment = comment.strip()
            if comment[0] == '/':
                return comment + '\n'
            elif '\n' in comment:
                return '/* ' + comment.replace('\n', '\n * ') + '\n */\n'
            else:
                return '// ' + comment + '\n'
        else:
            return ''

    @property
    def has_base_class(self):
        """
        Returns `True` if this class has a base class.
        """
        return self.base is not None

    @property
    def base_class_name(self) -> Optional[str]:
        """
        Returns the name of the base class if there is any or `None` otherwise.
        """
        if isinstance(self.base, str):
            return self.base
        else:
            return getattr(self.base, 'name', None)

    def save_to_file(self, path: Optional[Path] = None, generator: Optional[str] = None):
        """
        Saves the entire class to a file `name.java` in the specified path.
        """
        name = f"{self.name}.java"
        path = path.joinpath(name) if path else name
        if generator is None:
            generator = '/'.join(Path(__file__).parts[-2:])
        time = datetime.today().strftime('%d %b %Y %H:%M:%S')
        with open(path, 'wt', encoding='utf-8', newline='\n') as f:
            f.write(f"// File automatically generated by '{generator}' at {time}.\n\n")
            f.write(self.declaration)


# TODO devise a way to represent List<type> as a JavaClassOrInterface
# This would have to be a (partially?) bound form of a generic type.
# So that we can represent sequence types. The new type is managed
# so we find the same object each time we need such a type with the
# same generic and binding.

class JavaInterface(JavaClassOrInterface):
    # TODO make this consistent with Java Language
    # The construction from a class seems important,
    # but the comment seems preoccupied that alone.
    # Maybe a classmethod is needed?
    """
    Represents a Java interface.

    An interface can hold fields and methods (`JavaField` and
    `JavaMethod`).

    When constructed from a JavaClass as proptotype ...    
    it will translate the fields to getters
    and setters, and it will only include public and non-static
    members. That is, private and static members as well as
    constructors are simply ignored. This way, you can easily append
    all fields and methods from a class to an interface without having
    to worry which ones are actually public.
    """

    def __init__(
            self,
            name: str,
            modifiers: Iterable[str] = (),
            *,
            comment: Optional[str] = None,
            generics: Iterable[str] = (),
    ):
        super().__init__(name, modifiers, comment=comment, generics=generics)
        self._extends: Set[JavaInterface] = set() # extends

    def extends(self, iface: "JavaInterface"):
        assert isinstance(iface, JavaInterface)
        self._extends.add(iface)
        return self

    def add(self, item):
        if isinstance(item, JavaMethod):
            self.methods.append(item)
        elif isinstance(item, JavaField):
            self.fields.append(item)
        elif isinstance(item, (list, set, tuple)):
            for i in item:
                self.add(i)
        else:
            raise ValueError(f"cannot add '{item!r}' to Java interface")

    def add_all(self, other):
        """
        Adds all fields and methods of another class or interface to this interface.
        """
        if isinstance(other, (JavaClass, JavaInterface)):
            self.add(other.fields)
            self.add(other.methods)
        elif isinstance(other, (list, set, tuple)):
            for o in other:
                if isinstance(o, (JavaClass, JavaInterface)):
                    self.add_all(o)
                else:
                    self.add(o)
        else:
            raise ValueError(f"cannot add values from '{other}' to Java interface")

    @property
    def declaration(self) -> str:
        """
        Returns the interface's full declaration.
        """
        # TODO restructure to share code with JavaClass if possible
        code = []
        if self.package:
            code.append(f"package {self.package};\n")
        if self.imports:
            for t in sorted(self.imports, key=lambda x: x.qualname):
                code.append(f"import {t.qualname};")
            code.append('')
        prefix = (' '.join(m for m in _JAVA_MODIFIERS if m in self.modifiers) + ' ') if self.modifiers else ''
        generics = f"<{','.join(self.generics.values())}>" if self.generics else ''
        code.append(f"{self.get_comment()}{prefix}interface {self.name}{generics} {{\n")
        # TODO interface extends ...
        for field in self.fields:
            decls = field.interface_declarations()
            if decls:
                code.append(decls)
        for method in self.methods:
            decls = method.interface_declarations()
            if decls:
                code.append(decls)
        code.append('}')
        return '\n'.join(code)

    def get_comment(self) -> str:
        """
        Returns the comment associated with this object or the empty string.
        """
        if comment := self.comment:
            comment = comment.strip()
            if comment[0] == '/':
                return comment + '\n'
            elif '\n' in comment:
                return '/* ' + comment.replace('\n', '\n * ') + '\n */\n'
            else:
                return '// ' + comment + '\n'
        else:
            return ''

    @property
    def has_base_class(self) -> bool:
        return False

    def save_to_file(self, path: Optional[Path] = None, generator: Optional[str] = None):
        """
        Saves the entire class to a file `name.java` in the specified path.
        """
        name = f"{self.name}.java"
        path = path.joinpath(name) if path else name
        if generator is None:
            generator = '/'.join(Path(__file__).parts[-2:])
        time = datetime.today().strftime('%d %b %Y %H:%M:%S')
        with open(path, 'wt', encoding='utf-8', newline='\n') as f:
            f.write(f"// File automatically generated by '{generator}' at {time}.\n\n")
            f.write(self.declaration)


class JavaCodeScope:
    """
    When constructing the Java code to output there might be unresolved references or interdependent parts.  Using a
    JavaCodeScope we can have small code blocks (in curly braces) that are added to the body of Java methods but not
    fully resolved and turned into code until the full code has been generated and is ready to be shipped to the file.
    """
    # TODO Not used anywhere: consider removing support.
    # Tests for 'generate_code' abound, but we seem never to define it.
    def __init__(self):
        self.body = None
        self.level = 0

    def add(self, item):
        """
        Adds a line or nested scope to the body of this scope.
        """
        if isinstance(item, str) or hasattr(item, 'generate_code'):
            if isinstance(item, JavaCodeScope):
                item.level = max(self.level + 1, item.level)
            if isinstance(self.body, list):
                self.body.append(item)
            elif isinstance(self.body, str):
                self.body = [ self.body, item ]
            else:
                self.body = [ item ]
        elif isinstance(item, (list, tuple)):
            for i in item:
                self.add(i)
        else:
            raise ValueError(f"cannot add item to code: '{item}'")

    def generate_code(self) -> str:
        indent = '  ' * self.level
        prefix = indent + self._generate_prefix()
        indent = '\n      ' + indent
        body = indent.join(
            item.generate_code() if hasattr(item, 'generate_code') else item for item in self.body
        )
        return f"{prefix}{{{indent}{body}{indent}}}"

    def _generate_prefix(self) -> str:
        return ''


@dataclass
class PrimitiveInfo:
    """
    A PrimitiveInfo class holds two types, one representing a Java
    primitive type (e.g. int), and the other its boxed equivalent
    (e.g. Integer). The set includes (void, Void). The primitive
    types come with a default value as a string, which is a Java
    constant of acceptable type.
    """
    primitive: JavaType
    boxed: JavaClass


def _define_primitives() -> dict[str, PrimitiveInfo]:
    def box(name: str, boxed_name: str, default: str='null') -> tuple[str, PrimitiveInfo]:
        primitive = JavaType(name, default)
        boxed = JavaClass(boxed_name, PUBLIC_FINAL)
        return name, PrimitiveInfo(primitive, boxed)
    return dict([
        box('boolean', 'Boolean', 'false'),
        box('byte', 'Byte', '0'),
        box('char', 'Character', "'\\u0000'"),
        box('int', 'Integer', '0'),
        box('long', 'Long', '0L'),
        box('short', 'Short', '0'),
        box('double', 'Double', '0.'),
        box('float', 'Float', '0.f'),
        box('void', 'Void'),
    ])

# Maps names of Java primitive types to their javagen types.
JAVA_PRIMITIVES = _define_primitives()


def default_value_for_java_type(type: JavaType) -> str:
    """
    Returns a default initialisation value for the given type.  Unless it is a primitive type, this will simply
    be `null`.  The value is always returned as a string (Java code).
    """
    pb = JAVA_PRIMITIVES.get(type.name)
    if pb is not None:
        return pb.primitive.default_value
    else:
        return 'null'


# Add standard package "java.lang" to JavaPackage
JavaPackage.JAVA_LANG = JavaPackage("java.lang", types= \
    itertools.chain(
        # _JAVA_PRIMITIVES maps each primitive p to its boxed type b.
        (info.boxed for info in JAVA_PRIMITIVES.values()),
        # And for good measure ...
        (JavaClass(name, PUBLIC_FINAL) for name in ["Object", "String", ])
))

# Shorthands for java.lang types
VOID = JAVA_PRIMITIVES['void'].primitive
OBJECT = JavaPackage.JAVA_LANG['Object']


# Represent standard package "java.util" as a JavaPackage
JavaPackage.JAVA_UTIL = JavaPackage("java.util", types= \
    itertools.chain(
        (JavaInterface(name, PUBLIC, generics=['E']) for name in ["List", "Set"]),
        (JavaInterface(name, PUBLIC, generics=['K','E']) for name in ["Map"]),
        (JavaClass(name, PUBLIC, generics=['E']) for name in ["ArrayList"]),
        (JavaInterface(name, PUBLIC, generics=['K','E']) for name in ["HashMap"]),
    )
)


# Shorthands for java.util types
LIST: JavaInterface = JavaPackage.JAVA_UTIL['List']
LIST_IMPL: JavaClass = JavaPackage.JAVA_UTIL['ArrayList']
MAP: JavaInterface = JavaPackage.JAVA_UTIL['Map']
MAP_IMPL: JavaClass = JavaPackage.JAVA_UTIL['HashMap']



# Add to reserved names those in the further spaces now defined.
_JAVA_RESERVED_NAMES = frozenset(
    itertools.chain(
        _JAVA_RESERVED_NAMES,
        JAVA_PRIMITIVES.keys(),
        JavaPackage.JAVA_LANG.types.keys(),
        #JavaPackage.JAVA_UTIL.types.keys(),
    )
)



