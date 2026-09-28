"""
This module provides Python classes that can be used to describe Java
classes, and to generate the corresponding Java source code. The
classes here are based on the grammar of types declarations and method
definitions in The Java Language Specification SE 17 (JLS17). We make
simplifications and omissions, since we do not need all the concepts.

You can find an example of use at the end of this file.  The primary
use case is probably to have one or several instances of `JavaClass`,
where you may add `JavaVariable`s as fields and `JavaMethod`s.
`JavaVariable`s are also used to represent parameters of methods.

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
    allowed = re.compile(r"[a-zA-Z_$][a-zA-Z_0-9$]*")
    if not (allowed.fullmatch(name)):
        raise ValueError(f"A Java name contains only letters, digits and '_' ('{name}')")

    if name in _JAVA_RESERVED_NAMES:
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
_PUBLIC = ('public',)
_PUBLIC_FINAL = ('public', 'final')
_PUBLIC_STATIC = ('public', 'static')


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
    parent          -- containing class, package or None=primitive
    """
    def __init__(
            self,
            name: str,
            default_value: str,
            *,
            comment: Optional[str] = None,
            parent: "Optional[JavaClassOrInterface|JavaPackage]" = None,
    ):
        self.name = checked_java_name(name)
        self.comment = comment
        self._parent: Optional[JavaClassOrInterface|JavaPackage] = parent
        if isinstance(parent, JavaClassOrInterface):
            parent.nested[name] = self
        if default_value != "null":
            self._default_value = default_value

    def __repr__(self):
        return f"{self.__class__.__name__}({self.name!r})"

    @property
    def package(self) -> "JavaPackage|None":
        """Package ontaining this type"""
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


class JavaClassOrInterface(JavaType, JavaModifiersMixin):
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
            generics: Optional[list[str]|str] = None,
    ):
        assert parent is None or isinstance(parent, JavaClassOrInterface)
        super().__init__(name, "null", comment=comment, parent=parent)

        self.modifiers = JavaClassModifiers(modifiers)

        if isinstance(generics, str):
            generics = generics.split(',')

        # TODO make fields and methods dict
        self.fields: list[JavaField] = []
        self.methods: list[JavaMethod] = []
        self.nested: dict[str, JavaClassOrInterface] = {}
        self.generics: Optional[list[str]] = generics

        self.imports: Set[str] = set()
        self.expose_fields: Optional[str] = None

    def __repr__(self):
        return f"{self.__class__.__name__}('{self.name}')"

    def __str__(self):
        return self.name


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

    def __str__(self):
        return self.name

    def __repr__(self):
        return f"JavaPackage('{self.name}')"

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
        self.add_package(JavaPackage.JAVA_UTIL)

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


def _resolve(given: str | JavaType) -> JavaType:
    """Resolve a name to a type in primitives or standard packages"""
    if isinstance(given, JavaType):
        return given
    elif isinstance(given, str):
        type = JAVA_PRIMITIVES.get(given)
        if type:
            return type.primitive
        for pkg in (JavaPackage.JAVA_LANG, JavaPackage.JAVA_UTIL):
            type = pkg.get(given)
            if type:
                return type
    raise ValueError(f"unable to resolve {given!r} to a standard Java type")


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
            type: JavaType | str,
            *,
            comment: Optional[str] = None
    ):
        self.name = checked_java_name(name)
        self.type = _resolve(type)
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
            type: JavaType | str,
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
    A field member of a class. Fields are members with a value
    that must be given initially if they are final.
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
        return f"{self.type} {self.name}"


class JavaMethod(JavaMember):
    """
    Represents a Java method (or constructor via the subclass JavaConstructor).
    """

    def __init__(
            # TODO simplify and re-order. cls better set by add()?
            self,
            cls: 'JavaClass|JavaInterface',
            modifiers: Iterable[str],
            return_type: JavaType|str,
            name: str,
            args: Optional[JavaVariable|list[JavaVariable]] = None,
            body: Optional[str|list[str]|Callable] = None,
            *,
            comment: Optional[str] = None,
            generics: Optional[list[str]|str] = None,

            is_override: Optional[bool] = None
    ):
        return_type = _resolve(return_type)
        super().__init__(name, return_type, JavaMethodModifiers(modifiers), comment=comment)

        self.cls = cls

        if isinstance(generics, str):
            generics = generics.split(',')
        self.generics = generics

        self.modifiers = JavaMethodModifiers(modifiers)

        # TODO eliminate in favour of distinct JavaConstructor
        if self.is_constructor and return_type is None:
            self.java_return_type = name
        else:
            self.java_return_type = return_type if return_type is not None else 'void'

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

    def __repr__(self):
        return f"{self.__class__.__name__}({self.cls!r}, {self.name!r}, {self.java_return_type!r})"

    def __str__(self):
        return self._get_head() + ';'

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

    def _get_body(self) -> str:
        if isinstance(self.body, (list, tuple)):
            body = [
                item.generate_code() if hasattr(item, 'generate_code') else item for item in self.body
            ]
            return '    ' + '\n    '.join(body)
        elif isinstance(self.body, str):
            return '    ' + self.body
        elif self.is_constructor and self.body is None:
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

    def _get_head(self) -> str:
        p = 'public ' if self.is_public else 'private '
        if self.is_constructor:
            return f"{p}{self.name}({self._get_args()})"
        else:
            s = 'static ' if self.is_static else ''
            generics = f"<{','.join(self.generics)}> " if self.generics else ''
            return f"{p}{s}{generics}{self.java_return_type} {self.name}({self._get_args()})"

    def _get_iface_head(self, n: int) -> str:
        generics = f"<{','.join(self.generics)}> " if self.generics else ''
        return f"{generics}{self.java_return_type} {self.name}({self._get_args(n)});"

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
            head = f"{o}{p}{s}{generics}{self.java_return_type} {self.name}"
            ret = ('return ' if self.java_return_type != 'void' else '') + self.name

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
        return isinstance(self.cls, JavaClass) and self.cls.name == self.name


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
        super().__init__(cls, modifiers, cls, cls.name, args, body,
                         comment=comment, generics=generics,
                         is_override=False)

    def __repr__(self):
        return f"{self.__class__.__name__}({self.cls!r}, {self.name!r}, {self.java_return_type!r})"

    def __str__(self):
        return self._get_head() + ';'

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

    def _get_head(self) -> str:
        p = 'public ' if self.is_public else 'private '
        return f"{p}{self.name}({self._get_args()})"

    def _get_iface_head(self, n: int) -> str:
        generics = f"<{','.join(self.generics)}> " if self.generics else ''
        return f"{generics}{self.java_return_type} {self.name}({self._get_args(n)});"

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

# TODO Fix Memoized* types currently broken by changed signatures 

class JavaMemoizedMethod(JavaMethod):
    """
    A memoized method 'wraps' the actual method and stores any results (other than 'null') in a cache to be
    retrieved later if the method is called with the same argument.

    You should specify a hash_arg that is used to write and look up the memoization.  Otherwise, the function will
    simply go for the first argument, which is most probably not what you want, but serves the purpose of showing
    how it works.
    """

    def __init__(
            self,
            cls: 'JavaClass',
            name: str,
            java_return_type: str,
            modifiers: Iterable[str] = _PUBLIC,
            args: Optional[JavaVariable|list[JavaVariable]] = None,
            body: Optional[str|list[str]|Callable] = None,
            *,
            comment: Optional[str] = None,
            hash_arg: Optional[str] = None,
            hash_j_type: Optional[str] = None,
            is_override: Optional[bool] = None
    ):
        super().__init__(cls, modifiers, java_return_type, name, args, body, comment=comment,
                         is_override=is_override)
        self.hash_arg = hash_arg
        self.hash_j_type = hash_j_type
        self.memo_class = mc = JavaClass(
            'Memo',
            modifiers='private static'.split(),
            generics=['U']
        )
        mc.add( JavaVariable('item', 'U', is_final=True, is_exposed=True) )
        if cls:
            cls.add(self.memo_class)
            cls.imports.add('java.util.HashMap')
            cls.imports.add('java.util.Map')

    def _get_hash_arg_code(self) -> str:
        if self.hash_arg and '=' in self.hash_arg:
            return f"{self.hash_j_type} {self.hash_arg};"
        else:
            return ''

    def _get_head_private(self) -> str:
        s = 'static ' if self.is_static else ''
        ret_type = self.java_return_type
        return f"private {s}{ret_type} _{self.name}({self._get_args()})"

    @property
    def declaration(self) -> str:
        """
        Returns the full declaration of the function or method.
        """
        s = 'static ' if self.is_static else ''
        o = '@Override\n  ' if self.is_override and not self.is_constructor else ''
        if self.hash_j_type is None and self.args:
            hash_j_type = self.args[0].type
        else:
            hash_j_type = self.hash_j_type
        ret_type = JAVA_PRIMITIVES.get(self.java_return_type, self.java_return_type)
        return f"\n  private {s}final Map<{hash_j_type}, Memo<{ret_type}>> " \
               f"{self.name}_cache = new HashMap<>();\n" \
               f"  {o}{self._get_head()} {{\n{self.get_memoization_body()}\n  }}\n" \
               f"  {self._get_head_private()} {{\n{self._get_body()}\n  }}"

    def get_memoization_body(self) -> str:
        """
        This method is responsible for generating the code that goes into the memoization part.
        """
        args = ', '.join([a.name for a in self.args])
        if self.hash_arg:
            hash_arg = self.hash_arg
            if '=' in hash_arg:
                hash_arg = hash_arg[:hash_arg.index('=')].strip()
        elif self.args:
            hash_arg = self.args[0].name
        else:
            raise ValueError("missing argument for memoization")
        get_arg = self._get_hash_arg_code()
        if get_arg: get_arg += '\n    '
        ret_type = JAVA_PRIMITIVES.get(self.java_return_type, self.java_return_type)
        code = f"    {get_arg}Memo<{ret_type}> info = {self.name}_cache.get({hash_arg});\n" \
               f"    if (info != null) {{\n      return info.item;\n    }}\n" \
               f"    {self.java_return_type} result = _{self.name}({args});\n"
        # If the function returns a primitive type, we do not need to check whether the call was successful
        if ret_type != self.java_return_type:
            code += f"    {self.name}_cache.put({hash_arg}, new Memo<>(result));\n" \
                    f"    return result;"
        else:
            code += \
               f"    if (result != null) {{\n      {self.name}_cache.put({hash_arg}, new Memo<>(result));\n    }}\n" \
               f"    return result;"
        return code


class JavaMemoizedParserMethod(JavaMemoizedMethod):
    """
    This is a specialised version of the memoized method used for the parser, i.e. with a very specific
    memoization body.
    """

    def __init__(
            self,
            cls: 'JavaClass',
            name: str,
            java_return_type: str,
            args: Optional[JavaVariable|list[JavaVariable]] = None,
            body: Optional[str|list[str]|Callable] = None,
            *,
            comment: Optional[str] = None,
            is_non_empty_loop: bool = False,
            is_static: bool = False,
            is_public: bool = True,
            is_override: Optional[bool] = None
    ):
        super().__init__(cls, name, java_return_type, args, body, comment=comment,
                         hash_arg='m = this.mark()', hash_j_type='int',
                         is_static=is_static, is_public=is_public, is_override=is_override)
        self.is_non_empty_loop = is_non_empty_loop
        self.memo_class.add( JavaVariable('end_mark', 'int', is_exposed=True, is_final=True) )
        self.memo_class.add( JavaMethod(self.memo_class, ['public'], 'String', 'toString',
                                        body='if (item != null)\n      return item.toString() + ":~" + end_mark;\n'
                                             '    else\n      return "<null>:~" + end_mark;') )

    def get_memoization_body(self) -> str:
        """
        This method is responsible for generating the code that goes into the memoization part.
        """
        args = ', '.join([a.name for a in self.args])
        if self.hash_arg:
            hash_arg = self.hash_arg
            if '=' in hash_arg:
                hash_arg = hash_arg[:hash_arg.index('=')].strip()
        elif self.args:
            hash_arg = self.args[0].name
        else:
            raise ValueError("missing argument for memoization")
        get_arg = self._get_hash_arg_code()
        if get_arg: get_arg += '\n    '
        ret_type = JAVA_PRIMITIVES.get(self.java_return_type, self.java_return_type)
        code = f"    {get_arg}Memo<{ret_type}> info = {self.name}_cache.get({hash_arg});\n" \
               f"    if (info != null) {{\n" \
               f"      log(\"{self.name}() [cached]-> \" + info.toString());\n" \
               f"      this.reset(info.end_mark);\n" \
               f"      return info.item;\n" \
               f"    }}\n" \
               f"    logl(\"{self.name}() ...\");\n" \
               f"    this._level += 1;\n" \
               f"    {self.java_return_type} result = _{self.name}({args});\n" \
               f"    this._level -= 1;\n" \
               f"    log(\"{self.name}() [fresh]-> \", result);\n"
        # If the function returns a primitive type, we do not need to check whether the call was successful
        if ret_type != self.java_return_type:
            code += f"    {self.name}_cache.put({hash_arg}, new Memo<>(result, this.mark()));\n" \
                    f"    return result;"
        elif self.is_non_empty_loop:
            code += \
                f"    if (result.length > 0) {{\n" \
                f"      {self.name}_cache.put({hash_arg}, new Memo<>(result, this.mark()));\n" \
                f"      return result;" \
                f"    }}\n" \
                f"    return null;"
        else:
            code += \
               f"    if (result != null)\n" \
               f"      {self.name}_cache.put({hash_arg}, new Memo<>(result, this.mark()));\n" \
               f"    return result;"
        return code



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
            generics: Optional[list[str]|str] = None,
            visitable: bool = True,
    ):
        super().__init__(name, modifiers, comment=comment, generics=generics)

        self.base: JavaClass|None = base            # extends
        self._implements: Set[JavaInterface] = set() # implements

        self.constructor = JavaConstructor(self, ('public',))
        self.imports: Set[str] = set()       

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

    def add_field(self, name: str, j_type: str) -> JavaField:
        var = JavaField(name, j_type)
        self.add(var)
        return var

    def add_method(self, name: str, return_j_type: str|None = None) -> JavaMethod:
        method = JavaMethod(self, ('public',), return_j_type, name)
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
        lines = []
        if self.package:
            lines.append(f"package {self.package};\n")
        if self.imports:
            for i in sorted(self.imports):
                lines.append(f"import {i};")
            lines.append('')
        prefix = (' '.join(m for m in _JAVA_MODIFIERS if m in self.modifiers) + ' ') if self.modifiers else ''
        generics = f"<{', '.join(self.generics)}>" if self.generics else ''
        lines.append(f"{self.get_comment()}{prefix}class {self.name}{generics}{extends_decl}{implements_decl} {{")
        # Add fields
        for field in self.fields:
            lines.append(field.declaration)
        lines.append('')
        # If there are values to be included, get them (see `JavaPseudoEnum` below)
        gv = getattr(self, '_get_values', None)
        if gv and (value_decls := gv()):
            lines.append(value_decls)
            lines.append('')
        # Add any nested classes (if there are any)
        if self.nested:
            lines.append('')
            for cls in self.nested.values():
                decl = cls.declaration.replace('\n', '\n  ')
                lines.append('  ' + decl)
                lines.append('')
        # Add constructors if there are any fields (even by inheritance).
        if self.all_fields:
            lines.append(self.constructor.get_all_declarations())
            lines.append('')
        # Add getters and setters
        for field in self.fields:
            if not field.is_private and not field.is_exposed:
                lines.append(field.getter)
                if not field.is_readonly:
                    lines.append(field.setter)
        # Add methods
        for method in self.methods:
            lines.append(method.get_all_declarations())
        # If the field names should we exposed by a specific method, we do that, too
        ef = self._create_expose_fields_method()
        if ef is not None:
            lines.append(ef)
        lines.append('}')
        return '\n'.join(lines)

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
            generics: Optional[list[str]] = None,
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
            for i in sorted(self.imports):
                code.append(f"import {i};")
            code.append('')
        prefix = (' '.join(m for m in _JAVA_MODIFIERS if m in self.modifiers) + ' ') if self.modifiers else ''
        generics = f"<{','.join(self.generics)}>" if self.generics else ''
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


class JavaPseudoEnum(JavaClass):
    """
    This is not really an enum as we need the ability to have a specific base class.
    """

    def __init__(
            self,
            name: str,
            modifiers: Iterable[str] = (),
            base: str|JavaClass|None = None,
            **kwds
        ):
        # TODO Deal with visitable at ASDL level. (Not Java idea.)
        super().__init__(name, modifiers, base, visitable=False, **kwds)

        self.values: list[tuple[str, list]] = []

        self.add(JavaField('name', 'String', ('private', 'final')))
        self.add(JavaMethod(self, ('public',), 'String', 'toString', body='return this.name;'))
        self.add(JavaMethod(self, ('public',), self, 'valueOf', JavaVariable('s', 'String'), body=self._get_valueOf_method))

    def add(self, item):
        if isinstance(item, str):
            self.add_value(item, [])
        else:
            super().add(item)

    def add_value(self, value: str, args: Optional[list] = None):
        if args is None:
            args = []
        if isinstance(value, str) and value != '':
            for i, (n, a) in enumerate(self.values):
                if n == value:
                    self.values[i] = (value, args)
                    return
        self.values.append( (value, args) )

    def _get_valueOf_method(self) -> str:
        """
        Creates and returns the code body for the `valueOf`-method.
        """
        code = []
        for (value, _) in self.values:
            code.append(f"if (s.equals(\"{value}\"))\n      return {value};")
        code.append("throw new IllegalArgumentException(s);")
        return '    ' + '\n    '.join(code)

    def _get_values(self) -> str:
        """
        Creates the code for the value definitions that will be inserted into the class.
        """
        code = []
        for (value, args) in self.values:
            args = [f"\"{value}\""] + args
            code.append(f"  public static final {self.name} {value} = new {self.name}({', '.join(args)});")
        return '\n'.join(code)


class JavaVisitor(JavaClass):
    """
    Represents an actual visitor. Add the classes for which there
    should be a visit*() method by calls to add_visit_method().
    """
    def __init__(
            self,
            name: str,
            base:JavaClass = None,
            **kwds
    ):
        super().__init__(name, _PUBLIC, base, visitable=False, **kwds)

    def add_visit_method(self, item: JavaClass):
        """Add a method implementation corresponding to the class"""
        self.methods.append(
            JavaMethod(self, _PUBLIC, 'void', 'visit', JavaVariable('node', item),
                       body='// TODO visit fields of a ' + repr(item))
        )


class JavaVisitorInterface(JavaInterface):
    """
    Represents the interface visitors must implement. Add the classes
    for which there should be a visit*() method by calls to
    add_visit_method().
    """

    def add_visit_method(self, item: JavaClass):
        """Add a method implementation corresponding to the class"""
        self.methods.append(
            JavaMethod(self, _PUBLIC, 'void', 'visit', JavaVariable('node', item))
        )
        item.methods.append(
            JavaMethod(item, _PUBLIC, 'void', 'accept', JavaVariable('visitor', self),
                       body = 'visitor.visit(this);')
        )


class JavaCodeScope:
    """
    When constructing the Java code to output there might be unresolved references or interdependent parts.  Using a
    JavaCodeScope we can have small code blocks (in curly braces) that are added to the body of Java methods but not
    fully resolved and turned into code until the full code has been generated and is ready to be shipped to the file.
    """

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


def to_java_name(name: str, *, prefix=None,
                 start_with_upper: Optional[bool] = None,
                 suffix=None) -> str:
    """
    Translate a Python identifier in 'snake case' to 'camel case'.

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
    if java_name in _JAVA_RESERVED_NAMES:
        java_name += '_'
    return java_name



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
        boxed = JavaClass(boxed_name, _PUBLIC_FINAL)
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


def default_value_for_java_type(name: str) -> str:
    """
    Returns a default initialisation value for the given type.  Unless it is a primitive type, this will simply
    be `null`.  The value is always returned as a string (Java code).
    """
    pb = JAVA_PRIMITIVES.get(name)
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
        (JavaClass(name, _PUBLIC_FINAL) for name in ["Object", "String", ])
))

# Add standard package "java.util" to JavaPackage
JavaPackage.JAVA_UTIL = JavaPackage("java.util", types= \
    itertools.chain(
        (JavaInterface(name, _PUBLIC) for name in ["List", "Map", "Set"]),
        (JavaClass(name, _PUBLIC) for name in ["ArrayList"])
    )
)

# Add to reserved names those in the further spaces now defined.
_JAVA_RESERVED_NAMES = frozenset(
    itertools.chain(
        _JAVA_RESERVED_NAMES,
        JAVA_PRIMITIVES.keys(),
        JavaPackage.JAVA_LANG.types.keys(),
        JavaPackage.JAVA_UTIL.types.keys(),
    )
)


def main():

    def print_declaration(obj: JavaClassOrInterface):
            print(obj.declaration)
            print('-' * 50)

    # Here is a simple class with some fields and methods
    jc = JavaClass('Test', ()).extends(JavaClass('Ancestor'))
    jc.add(JavaField('caption', 'String', ('public', 'final')))
    jc.add(JavaField('posX', 'int')) # .is_optional = True
    jc.add(JavaField('posY', 'int')) # .is_optional = True
    jc.add(jm:=JavaMethod(jc, _PUBLIC, 'String', 'show'))
    jm.add('this.visible = true;')
    # jc.add(JavaMemoizedMethod(jc, 'eval', 'int', [JavaVariable('code', 'String')],
    #                           body='return Integer.parse(code);',
    #                           hash_arg='code', hash_j_type='String'))
    print_declaration(jc)

    # The interface is generated automatically from the class above
    iface = JavaInterface('TestI')
    iface.add_all(jc)
    print_declaration(iface)

    # Enums are fully reimplemented, allowing us the flexibility to have custom base classes
    en = JavaPseudoEnum('BinOp')
    en.add(['Add', 'Sub', 'Mul', 'Div'])
    print_declaration(en)


if __name__ == '__main__':
    main()


